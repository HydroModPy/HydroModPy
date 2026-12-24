"""What a user, a script or a server may ask, one function per verb.

A verb takes plain arguments (texts, numbers, lists, a `Call`) and gives plain results (a dict, a
table, a list of paths), so it goes through JSON. It holds no science and no rule of its own: it
opens what a path names and calls the function that does the work.

The command line is made from this file: `VERBS` lists the functions, the signature gives the options
(positional before the `*`) and the docstring gives the help. An argument is documented by the text of its `Annotated` type.
"""

from __future__ import annotations

import tomllib
from pathlib import Path
from typing import Annotated, Any

import pandas as pd

from hydromodpy.calibration.journal import Session, open_session
from hydromodpy.call import Call, request_stop
from hydromodpy.config.load import load, read_assignments, value_of
from hydromodpy.config.schema import ProjectBase
from hydromodpy.errors import (
    CalibrationError,
    DataError,
    HmpError,
    NotFoundError,
    PipelineError,
    StoreError,
    UsageError,
)
from hydromodpy.options import reads_text
from hydromodpy.platform import host_name
from hydromodpy.runs import run as reader
from hydromodpy.runs.folder import now
from hydromodpy.runs.run import Run

PROJECT_FILES = ("project.toml", "project.json")
"""Names of the project file of a folder, the first one found."""

Project = Annotated[str, "project file, TOML or JSON, or the folder that holds project.toml"]
RunPath = Annotated[str, "folder of a run, or its name in the current folder for its last version"]
Overlays = Annotated[list[str], "TOML or JSON file laid over the project, may be repeated"]
Sets = Annotated[list[str], "key.path=value laid over the project, may be repeated"]


# -- what a path names ------------------------------------------------------------------------


def project_file(path: str | Path) -> Path:
    """The project file a path names.

    Parameters
    ----------
    path : str | Path
        Project file, or the folder that holds project.toml.

    Returns
    -------
    Path
        Resolved path of the project file.

    Raises
    ------
    NotFoundError
        When there is no project file at this place.
    """
    file = Path(path).expanduser()
    if file.is_dir():
        there = [file / name for name in PROJECT_FILES if (file / name).is_file()]
        file = there[0] if there else file / PROJECT_FILES[0]
    if not file.is_file():
        raise NotFoundError(f"no project file at {file}, `hmp init` writes one", code="E823")
    return file.resolve()


def project_of(path: str | Path, overlay: list[str] = (), set: list[str] = ()) -> ProjectBase:  # noqa: A002
    """The project a path names, with its overlays and its values.

    Parameters
    ----------
    path : str | Path
        Project file, or the folder that holds project.toml.
    overlay : list[str], optional
        Files laid over the project file.
    set : list[str], optional
        Assignments `key.path=value` laid over the project.

    Returns
    -------
    ProjectBase
        The loaded project.
    """
    return load(project_file(path), tuple(overlay), read_assignments(set))


def run_of(path: str | Path, root: Path | None = None) -> Run:
    """The run a path or a name names.

    Parameters
    ----------
    path : str | Path
        Folder of a run, or its name.
    root : Path | None, optional
        Folder of the project where a name is looked up, the current folder when None.

    Returns
    -------
    Run
        The run.

    Raises
    ------
    NotFoundError
        When a path holds no run folder.
    """
    given = Path(path).expanduser()
    if given.is_dir() and (given / "outcome.json").is_file():
        return reader.open(given)
    if given.is_absolute() or given.name != str(given):
        raise NotFoundError(
            f"no run folder at {given}, a run is `runs/<name>` or its name", code="E002"
        )
    return reader.named(root or Path.cwd(), given.name)


def open(path: Annotated[str, "project file or run folder"]) -> ProjectBase | Run:  # noqa: A001
    """Open what a path names: a run, or a project.

    Parameters
    ----------
    path : str
        Project file, project folder or run folder.

    Returns
    -------
    ProjectBase | Run
        The run of a run folder, else the project.
    """
    at = Path(path).expanduser()
    if (at / "outcome.json").is_file():
        return reader.open(at)
    return project_of(at)


# -- play -------------------------------------------------------------------------------------


def run(
    project: Project,
    *,
    overlay: Overlays = (),
    set: Sets = (),  # noqa: A002
    force: Annotated[bool, "compute again even when the same solution is there"] = False,
    resume: Annotated[bool, "take the last failed or stopped run of this name again"] = False,
    until: Annotated[str | None, "solve nothing, stop after site, data, mesh or model"] = None,
    call: Call | None = None,
) -> dict[str, Any]:
    """Run a project file and give its run.

    Parameters
    ----------
    project : Project
        Project file, or the folder that holds project.toml.
    overlay : Overlays, optional
        Files laid over the project file.
    set : Sets, optional
        Assignments `key.path=value` laid over the project.
    force : bool, optional
        Compute again even when the same solution is there.
    resume : bool, optional
        Take the last failed or stopped run of this name again.
    until : str | None, optional
        Step to stop after, without a solve: site, data, mesh or model. It is `[run] until`, and
        None leaves the one of the project.
    call : Call | None, optional
        Bounds, data root, stop flag and clock of the work, None for a local call that allows every
        host and path.

    Returns
    -------
    dict[str, Any]
        Description of the run.

    Raises
    ------
    UsageError
        When the project has a `[sites]` table.
    """
    from hydromodpy.pipeline.run import run as play

    set = [*set, f'run.until="{until}"'] if until is not None else set  # noqa: A001
    loaded = project_of(project, overlay, set)
    call = loaded.call(call)
    if loaded.sites is not None:
        raise UsageError(f"{project} has a [sites] table, play it with `hmp campaign`", code="E001")
    return described(play(loaded, call, force=force, resume=resume))


def check(
    project: Project,
    *,
    inputs: Annotated[bool, "also read the data and build the model, solve nothing"] = False,
    overlay: Overlays = (),
    set: Sets = (),  # noqa: A002
    call: Call | None = None,
) -> dict[str, Any]:
    """Read a project file and say whether it holds together, without solving anything.

    Parameters
    ----------
    project : Project
        Project file, or the folder that holds project.toml.
    inputs : bool, optional
        Also read the data and build the model, solve nothing.
    overlay : Overlays, optional
        Files laid over the project file.
    set : Sets, optional
        Assignments `key.path=value` laid over the project.
    call : Call | None, optional
        Bounds, data root, stop flag and clock of the work, None for a local call that allows every
        host and path.

    Returns
    -------
    dict[str, Any]
        Keys `project`, `run` and `valid`, with `faces` and `periods` when `inputs` is True.
    """
    from hydromodpy.pipeline.site import check_dem_file
    from hydromodpy.runs.export import check_destinations, targets_of

    loaded = project_of(project, overlay, set)
    call = loaded.call(call)
    check_dem_file(loaded, call)
    check_destinations(targets_of(loaded.export), call.root, call)
    said = {"project": str(project_file(project)), "run": loaded.run.name, "valid": True}
    if inputs:
        from hydromodpy.pipeline.prepare import prepare

        made = prepare(loaded, call, until=loaded.run.until or "model")
        said |= {} if made.grid is None else {"faces": made.grid.n_cells}
        said |= {} if made.model is None else {"periods": made.model.time.ends.size}
    return said


def spinup(
    project: Project,
    *,
    overlay: Overlays = (),
    set: Sets = (),  # noqa: A002
    call: Call | None = None,
) -> pd.DataFrame:
    """Play the window of a project again and again until its first head settles.

    Parameters
    ----------
    project : Project
        Project file, or the folder that holds project.toml.
    overlay : Overlays, optional
        Files laid over the project file.
    set : Sets, optional
        Assignments `key.path=value` laid over the project.
    call : Call | None, optional
        Bounds, data root, stop flag and clock of the work, None for a local call that allows every
        host and path.

    Returns
    -------
    pd.DataFrame
        One row per cycle: `run`, `head_change_m`, `stage_change_m` (in m) and `settled`.
    """
    from hydromodpy.pipeline.spinup import spinup as loop

    result = loop(project_of(project, overlay, set), call)
    rows = [(c.run.name, c.d_head, c.d_stage) for c in result.cycles]
    out = pd.DataFrame(rows, columns=["run", "head_change_m", "stage_change_m"])
    out["settled"] = [False] * (len(out) - 1) + [result.converged]
    return out


def campaign(
    project: Project,
    *,
    overlay: Overlays = (),
    set: Sets = (),  # noqa: A002
    case: Annotated[int | None, "play one case only: a task of a Slurm array"] = None,
    collect: Annotated[bool, "play nothing, gather what the cases gave"] = False,
    slurm: Annotated[bool, "play nothing, write campaign.slurm, one task per case"] = False,
    partition: Annotated[str | None, "partition of the Slurm array"] = None,
    time: Annotated[str, "time of a Slurm task"] = "01:00:00",
    cpus: Annotated[int, "processors of a Slurm task"] = 1,
    memory: Annotated[str, "memory of a Slurm task"] = "4 GB",
    call: Call | None = None,
) -> Any:
    """Play a project on every site of its [sites] table, and give the table of the results.

    Parameters
    ----------
    project : Project
        Project file, or the folder that holds project.toml.
    overlay : Overlays, optional
        Files laid over the project file.
    set : Sets, optional
        Assignments `key.path=value` laid over the project.
    case : int | None, optional
        Number of the only case to play, a task of a Slurm array.
    collect : bool, optional
        Play nothing, gather what the cases gave.
    slurm : bool, optional
        Play nothing, write campaign.slurm with one task per case.
    partition : str | None, optional
        Partition of the Slurm array.
    time : str, optional
        Time limit of a Slurm task.
    cpus : int, optional
        Processors of a Slurm task.
    memory : str, optional
        Memory of a Slurm task.
    call : Call | None, optional
        Bounds, data root, stop flag and clock of the work, None for a local call that allows every
        host and path.

    Returns
    -------
    Any
        Text of the Slurm script, dict of one case, or table of the results without geometry.

    Raises
    ------
    PipelineError
        When one case or more failed or stopped.
    """
    from hydromodpy.campaign import cluster
    from hydromodpy.campaign.run import run_project

    loaded = project_of(project, overlay, set)
    if slurm:
        return cluster.script(
            loaded,
            file=project_file(project).name,
            partition=partition,
            time=time,
            cpus=cpus,
            memory=memory,
            data_root=call.data_root if call and call.data_root != loaded.root else None,
            overlay=overlay,
            set=set,
        )
    if case is not None:
        played = cluster.one(loaded, case, call)
        if played["status"] == "failed":
            raise PipelineError(f"{played['run']} failed: {played['error']}", code="E511")
        return {key: played[key] for key in ("run", "status", "error", "seconds")}
    frame = cluster.collect(loaded, call) if collect else run_project(loaded, call)
    failed = frame["run"][frame["status"].isin(["failed", "stopped"])].tolist()
    if failed:
        raise PipelineError(
            f"{len(failed)} of {len(frame)} cases failed ({', '.join(failed[:5])}), "
            f"campaigns/{loaded.run.name}.parquet says why, the others are done",
            code="E511",
        )
    return frame.drop(columns="geometry")


def calibrate(
    project: Project,
    *,
    overlay: Overlays = (),
    set: Sets = (),  # noqa: A002
    phase: Annotated[str | None, "end after this phase, the ones before are read back"] = None,
    method: Annotated[str | None, "search method, instead of the ones of the project"] = None,
    max_trials: Annotated[int | None, "largest number of trials of each phase"] = None,
    seed: Annotated[int | None, "seed of the draws"] = None,
    parallel: Annotated[int | None, "trials played at once"] = None,
    keep: Annotated[str | None, "trials kept as runs: best, all, none or a number"] = None,
    force: Annotated[bool, "solve every point again, in a new session"] = False,
    list_phases: Annotated[bool, "play nothing, list the phases"] = False,
    dry_run: Annotated[bool, "solve nothing, prepare every phase and say what it does"] = False,
    call: Call | None = None,
) -> Any:
    """Fit the parameters of [calibration], on one site or on every site of [sites].

    A session that stopped goes on with the same command.

    Parameters
    ----------
    project : Project
        Project file, or the folder that holds project.toml.
    overlay : Overlays, optional
        Files laid over the project file.
    set : Sets, optional
        Assignments `key.path=value` laid over the project.
    phase : str | None, optional
        Phase to end after, the ones before are read back.
    method : str | None, optional
        Search method used instead of the ones of the project.
    max_trials : int | None, optional
        Largest number of trials of each phase.
    seed : int | None, optional
        Seed of the draws.
    parallel : int | None, optional
        Number of trials played at once.
    keep : str | None, optional
        Trials kept as runs: best, all, none or a number.
    force : bool, optional
        Solve every point again, in a new session.
    list_phases : bool, optional
        Play nothing, list the phases.
    dry_run : bool, optional
        Solve nothing, prepare every phase and say what it does.
    call : Call | None, optional
        Bounds, data root, stop flag and clock of the work, None for a local call that allows every
        host and path.

    Returns
    -------
    Any
        One row per phase and search when nothing is solved, else the summary of the session.

    Raises
    ------
    CalibrationError
        When the session does not end with the status `completed`.
    """
    from hydromodpy.campaign.calibrate import site_projects
    from hydromodpy.pipeline.calibrate import calibrate as play
    from hydromodpy.pipeline.calibrate import plan

    loaded = project_of(project, overlay, set)
    call = loaded.call(call)
    sites = None if loaded.sites is None else site_projects(loaded, call)
    asked = {
        "until": phase,
        "method": method,
        "max_trials": max_trials,
        "seed": seed,
        "parallel": parallel,
        "keep": int(keep) if keep is not None and keep.isdigit() else keep,
    }
    if list_phases or dry_run:
        return plan(loaded, call, sites=sites, prepare=dry_run, **asked)
    session = play(loaded, call, sites=sites, force=force, **asked)
    if session.status != "completed":
        raise CalibrationError(
            f"{session.name} did NOT converge, what it found is in {session.path / 'report.md'}",
            code="E600",
        )
    return session_described(session)


def session_described(session: Session) -> dict[str, Any]:
    """What a session found, in one flat table.

    Parameters
    ----------
    session : Session
        Calibration session, from `pipeline.calibrate.calibrate`.

    Returns
    -------
    dict[str, Any]
        Keys `session`, `status`, `cost`, one per best value of a parameter, and `runs`.
    """
    best = session.document["best"]
    return {
        "session": str(session.path),
        "status": session.status,
        "cost": best["cost"],
        **best["values"],
        "runs": list(session.runs()),
    }


def promote(
    session: Annotated[str, "folder of a session"],
    trial: Annotated[int, "number of the trial"],
    *,
    phase: Annotated[str | None, "phase of the trial, the last one by default"] = None,
    site: Annotated[str | None, "site, when the session has several"] = None,
    call: Call | None = None,
) -> dict[str, Any]:
    """Make a run of one trial of a calibration.

    Parameters
    ----------
    session : str
        Folder of a session.
    trial : int
        Number of the trial.
    phase : str | None, optional
        Phase of the trial, the last one when None.
    site : str | None, optional
        Site, when the session has several.
    call : Call | None, optional
        Bounds, data root, stop flag and clock of the work, None for a local call that allows every
        host and path.

    Returns
    -------
    dict[str, Any]
        Description of the new run.
    """
    from hydromodpy.pipeline.calibrate import promote as play

    return described(play(open_session(session), trial, phase=phase, site=site, call=call))


def replay(
    run: RunPath,
    *,
    strict: Annotated[bool, "fail when a field differs at all"] = False,
    call: Call | None = None,
) -> dict[str, Any]:
    """Compute a run again from what its folder keeps, and compare the two.

    Parameters
    ----------
    run : RunPath
        Folder of a run, or its name in the current folder for its last version.
    strict : bool, optional
        Fail when a field differs at all.
    call : Call | None, optional
        Bounds, data root, stop flag and clock of the work, None for a local call that allows every
        host and path.

    Returns
    -------
    dict[str, Any]
        Keys `run` (folder of the new run) and `largest_gap` (largest gap of each field).

    Raises
    ------
    PipelineError
        When `strict` is True and a field differs.
    """
    from hydromodpy.pipeline.replay import replay as play

    again, gaps = play(run_of(run), call)
    moved = {name: gap for name, gap in gaps.items() if gap > 0.0}
    if strict and moved:
        raise PipelineError(
            f"{again.name} differs from {run_of(run).name} (largest gap per field: {moved}), "
            "compare the version and the binaries in their provenance.json",
            code="E504",
        )
    return {"run": str(again.path), "largest_gap": gaps}


def stop(run: Annotated[str, "run or calibration session"]) -> dict[str, Any]:
    """Ask a run or a calibration that is being solved to stop at its next step.

    Parameters
    ----------
    run : str
        Run or calibration session.

    Returns
    -------
    dict[str, Any]
        Keys `session` or `run` (its folder) and `asked`.

    Raises
    ------
    UsageError
        When it is not running.
    """
    if (Path(run) / "session.json").is_file():
        session = open_session(run)
        if session.status != "running":
            raise UsageError(f"{session.name} is {session.status}, nothing to stop", code="E001")
        request_stop(session.path, at=now(), host=host_name())
        return {"session": str(session.path), "asked": "stop"}
    found = run_of(run)
    if found.status != "running":
        raise UsageError(f"{found.name} is {found.status}, there is nothing to stop", code="E001")
    request_stop(found.path, at=now(), host=host_name())
    return {"run": str(found.path), "asked": "stop"}


# -- look -------------------------------------------------------------------------------------


def described(run: Run) -> dict[str, Any]:
    """What a run is, in one flat table.

    Parameters
    ----------
    run : Run
        Run to describe.

    Returns
    -------
    dict[str, Any]
        Keys `run`, `run_id`, `status`, `label`, `reason`, `started`, `ended` and `error`.
    """
    from hydromodpy.runs.label import label

    outcome, judged = run.outcome(), label(run)
    facts = run.manifest()["facts"] if run.status == "completed" else {}
    return {
        "run": str(run.path),
        "run_id": run.run_id,
        "status": run.status,
        "label": judged.name,
        "reason": judged.reason,
        "started": outcome["started_at"],
        "ended": outcome["ended_at"],
        "error": outcome["error"],
        **{key: facts[key] for key in ("until", "area_km2", "cells") if facts.get("until")},
    }


def status(
    root: Annotated[str, "folder of the project"] = ".",
    *,
    name: Annotated[str | None, "name of the runs, without their version"] = None,
    label: Annotated[str | None, "failed, exploratory, calibrated or evaluated"] = None,
) -> pd.DataFrame:
    """List the runs of a project, the newest first.

    Parameters
    ----------
    root : str, optional
        Folder of the project.
    name : str | None, optional
        Name of the runs, without their version.
    label : str | None, optional
        Label of the runs: failed, exploratory, calibrated or evaluated.

    Returns
    -------
    pd.DataFrame
        One row per run, the newest first.
    """
    from hydromodpy.runs import catalog

    return catalog.table(catalog.find(root, name=name, label=label))


def show(
    run: RunPath,
    what: Annotated[str | None, "field, series, table, `fields`, `profile` or `config`"] = None,
    *,
    station: Annotated[str | None, "station of a series"] = None,
    time: Annotated[str | None, "date of a field, its last one when unset"] = None,
) -> Any:
    """Show a run: what it is, or one of its fields, series and tables.

    Parameters
    ----------
    run : RunPath
        Folder of a run, or its name in the current folder for its last version.
    what : str | None, optional
        Field, series, table, `fields`, `profile` or `config`. None describes the run.
    station : str | None, optional
        Station of a series.
    time : str | None, optional
        Date of a field, its last one when None.

    Returns
    -------
    Any
        Description of the run, the asked table or series, or the statistics of a field.
    """
    found = run_of(run)
    if what is None:
        return described(found)
    if what in ("fields", "profile", "config"):
        return getattr(found, what)()
    if what in found.tables():
        return found.table(what).drop(columns="geometry", errors="ignore")
    if what == "timeseries" or what in found.series_names():
        return found.series(what, station).reset_index()
    field = found.field(what)
    if "time" in field.dims:
        field = field.isel(time=found.period(time or "last"))
    values = field.to_series().dropna()
    summary = {"field": field.name, "units": field.attrs.get("units"), "cells": len(values)}
    return summary | values.describe()[["min", "25%", "50%", "mean", "75%", "max"]].to_dict()


def compare(
    runs: Annotated[list[str], "two runs or more"],
    *,
    field: Annotated[str | None, "a field to subtract, on the same mesh"] = None,
) -> pd.DataFrame:
    """Say what differs between runs: their options, their version, their scores, their budget.

    Parameters
    ----------
    runs : list[str]
        Two runs or more, as folders or names.
    field : str | None, optional
        Field to subtract between two runs on the same mesh.

    Returns
    -------
    pd.DataFrame
        Table of what differs, or statistics of the difference of the field.

    Raises
    ------
    UsageError
        When a field is given with other than two runs.
    """
    from hydromodpy.runs import catalog

    found = [run_of(r) for r in runs]
    if field is None:

        def values_of(one: Run) -> dict:
            """Give the options of a run as read from its config.toml.

            Parameters
            ----------
            one : Run
                One of the compared runs.

            Returns
            -------
            dict
                Options in JSON form, empty when the file is refused.
            """
            try:
                return load(one.path / "config.toml").model_dump(mode="json")
            except HmpError:  # a run of another version: its words are compared
                return {}

        return catalog.compare(found, values_of).reset_index()
    if len(found) != 2:
        raise UsageError(f"a difference of {field} takes two runs, got {len(found)}", code="E001")
    gap = catalog.difference(*found, field).to_series().dropna().describe()
    return gap.rename_axis("statistic").reset_index(name=field)


def query(
    sql: Annotated[str, "a SELECT on the tables of the runs: budgets, timeseries, runs..."],
    root: Annotated[str, "folder of the project"] = ".",
) -> pd.DataFrame:
    """Ask the tables of every completed run at once, in SQL.

    Parameters
    ----------
    sql : str
        SELECT on the tables of the runs, such as budgets, timeseries or runs.
    root : str, optional
        Folder of the project.

    Returns
    -------
    pd.DataFrame
        Result of the query.
    """
    from hydromodpy.runs import catalog

    return catalog.query(root, sql)


# -- give -------------------------------------------------------------------------------------


def export(
    run: RunPath,
    variable: Annotated[list[str], "fields, series or tables"] = (),
    *,
    time: Annotated[str | None, 'a date, "first" or "last"'] = None,
    period: Annotated[tuple[str, str] | None, "first and last date"] = None,
    space: Annotated[str | None, "catchment, points, or a file of zones"] = None,
    zone_id: Annotated[str | None, "column that names the zones"] = None,
    every: Annotated[str | None, "month, year or run"] = None,
    statistic: Annotated[str | None, "mean, min, max, sum, median or p10"] = None,
    format: Annotated[str | None, "from the extension of the file when unset"] = None,  # noqa: A002
    folder: Annotated[str | None, "folder of the file"] = None,
    file: Annotated[str | None, "name of the file"] = None,
    crs: Annotated[str | None, "projection of the file"] = None,
    resolution: Annotated[str | None, "pixel of a raster"] = None,
    layer: Annotated[int | None, "layer, 0 at the top"] = None,
    solute: Annotated[str | None, "solute of a concentration"] = None,
    nodata: Annotated[float | None, "value of an empty pixel"] = None,
    deliver_to: Annotated[list[str], "folder or ftp, ftps, sftp address that gets a copy"] = (),
    deliver: Annotated[bool, "write nothing, send the exports that did not arrive"] = False,
    list: Annotated[bool, "say what the run can export, and write nothing"] = False,  # noqa: A002
    call: Call | None = None,
) -> Any:
    """Write a field, a series or a table of a run in a file.

    Parameters
    ----------
    run : RunPath
        Folder of a run, or its name in the current folder for its last version.
    variable : list[str], optional
        Fields, series or tables to write.
    time : str | None, optional
        A date, "first" or "last".
    period : tuple[str, str] | None, optional
        First and last date.
    space : str | None, optional
        `catchment`, `points`, or a file of zones.
    zone_id : str | None, optional
        Column that names the zones.
    every : str | None, optional
        `month`, `year` or `run`.
    statistic : str | None, optional
        `mean`, `min`, `max`, `sum`, `median` or `p10`.
    format : str | None, optional
        Format of the file, from its extension when None.
    folder : str | None, optional
        Folder of the file.
    file : str | None, optional
        Name of the file.
    crs : str | None, optional
        Projection of the file.
    resolution : str | None, optional
        Pixel of a raster.
    layer : int | None, optional
        Layer, 0 at the top.
    solute : str | None, optional
        Solute of a concentration.
    nodata : float | None, optional
        Value of an empty pixel.
    deliver_to : list[str], optional
        Folders or ftp, ftps, sftp addresses that get a copy.
    deliver : bool, optional
        Write nothing, and send the exports of the run that did not arrive, or changed since.
    list : bool, optional
        Say what the run can export, and write nothing.
    call : Call | None, optional
        Bounds, data root, stop flag and clock of the work, None for a local call that allows every
        host and path.

    Returns
    -------
    Any
        Paths of the written files, what the run can export, or what `deliver` sent.

    Raises
    ------
    UsageError
        When `deliver` comes with another option.
    DataError
        When a file is still not delivered.
    """
    from hydromodpy.runs.export import (
        ExportOptions,
        available,
        check_destinations,
        deliver_again,
        options_of,
        targets_of,
    )
    from hydromodpy.runs.export import export as write

    given = {
        k: v for k, v in locals().items() if k in ExportOptions.model_fields and v not in (None, ())
    }
    if zone_id is not None:
        given["space"] = {"path": space, "zone_id": zone_id}
    found = run_of(run)
    if deliver:
        if list or given:
            raise UsageError("--deliver sends the exports already written, alone", code="E001")
        sent = deliver_again(found, call)
        failed = sent[~sent["state"].isin(["sent", "already there"])]
        if len(failed):
            first = failed.iloc[0]
            raise DataError(
                f"{len(failed)} of {len(sent)} files are not delivered. {first['file']}: "
                f"{first['state']}",
                code="E205",
            )
        return sent
    if list or not variable:
        return available(found)
    if deliver_to:
        check_destinations(targets_of([options_of(given)]), found.path.parent.parent, call)
    return [str(file) for file in write(found, given, call)]


def subject_named(path: str | Path) -> Any:
    """What a figure or a report is about: a run, a calibration session or a table of sites.

    Parameters
    ----------
    path : str | Path
        Run, session folder or result table of a campaign.

    Returns
    -------
    Any
        The session, the table of sites or the run.
    """
    given = Path(path).expanduser()
    if (given / "session.json").is_file():
        return open_session(given)
    from hydromodpy.campaign.sites import TABLES, read_results

    if given.suffix.lower() in TABLES and not given.is_dir():
        return read_results(given)
    return run_of(path)


def _figures_of(subject: Any) -> dict[str, Any]:
    """The `[figures]` recorded with a run or a session, empty elsewhere.

    Parameters
    ----------
    subject : Any
        Run, session or table of sites, from `api.verbs.subject_named`.

    Returns
    -------
    dict[str, Any]
        The recorded table, empty when there is none.
    """
    recorded = getattr(subject, "path", None) and subject.path / "config.toml"
    if not recorded or not recorded.is_file():
        return {}
    return tomllib.loads(recorded.read_text(encoding="utf-8")).get("figures", {})


def _look_of(subject: Any) -> Any:
    """The `[figures.style]` recorded with a run or a session, the default one elsewhere.

    Parameters
    ----------
    subject : Any
        Run, session or table of sites, from `api.verbs.subject_named`.

    Returns
    -------
    Any
        Figure style.
    """
    from hydromodpy.figure_style import Style

    return Style.model_validate(_figures_of(subject).get("style", {}))


def figure(
    subject: Annotated[
        str | None, "run, folder of a calibration session, or result table of a campaign"
    ] = None,
    name: Annotated[str | None, "name of the figure, the list of them when unset"] = None,
    *,
    set: Annotated[list[str], "option=value of the figure, may be repeated"] = (),  # noqa: A002
    format: Annotated[list[str], "png, svg or pdf, may be repeated"] = ("png",),  # noqa: A002
    file: Annotated[str | None, "file without its extension, figures/<name> when unset"] = None,
) -> Any:
    """Draw a figure of a run, a calibration or a campaign, or list the ones there are.

    Parameters
    ----------
    subject : str | None, optional
        Run, folder of a calibration session, or result table of a campaign.
    name : str | None, optional
        Name of the figure, None lists the figures.
    set : list[str], optional
        Options `option=value` of the figure.
    format : list[str], optional
        Formats of the files: png, svg or pdf.
    file : str | None, optional
        Path of the file without its extension, `figures/<name>` of the subject when None.

    Returns
    -------
    Any
        Table of the figures, or paths of the written files.

    Raises
    ------
    UsageError
        When a format, an option or the file of a table is refused.
    """
    from hydromodpy.figures.request import SAVED_AS, catalogue, draw, options_class, write

    if name is None:
        return catalogue(None if subject is None else subject_named(subject))
    if unknown := sorted({*format} - {*SAVED_AS}):
        raise UsageError(f"no format {unknown[0]}, use one of {', '.join(SAVED_AS)}", code="E001")
    options, known = {}, options_class(name).model_fields
    for text in set:
        key, equal, right = text.partition("=")
        if not equal:
            raise UsageError(f"--set {text!r} has no '=', write option=value", code="E001")
        key, value = key.strip(), value_of(right)
        text_only = key in known and reads_text(known[key].annotation)
        options[key] = right.strip() if text_only and not isinstance(value, str) else value
    found = subject_named(subject)
    if file is None and not hasattr(found, "path"):
        raise UsageError("a table has no folder, give --file", code="E001")
    path = Path(file).expanduser() if file else found.path / "figures" / name
    return [
        str(one) for one in write(draw(name, found, options, style=_look_of(found)), path, format)
    ]


def report(
    subject: Annotated[str, "run, folder of a calibration session, or result table of a campaign"],
    file: Annotated[str | None, "page to write, figures/report.html of the folder if unset"] = None,
    *,
    figure: Annotated[list[str], "figure of the page, may be repeated"] = (),
    mapped_cases: Annotated[int, "most cases the maps of a campaign show"] = 4,
) -> dict[str, Any]:
    """Write the report of a run, a calibration or a campaign: one HTML page with its figures.

    Parameters
    ----------
    subject : str
        Run, folder of a calibration session, or result table of a campaign.
    file : str | None, optional
        Page to write, `figures/report.html` of the folder when None.
    figure : list[str], optional
        Figures of the page.
    mapped_cases : int, optional
        Most cases the maps of a campaign show.

    Returns
    -------
    dict[str, Any]
        Key `report`, the path of the page.
    """
    from hydromodpy.figures.report import report as write

    found = subject_named(subject)
    page = write(
        found,
        file,
        figures=figure or None,
        also=None if figure else _figures_of(found).get("draw"),
        mapped_cases=mapped_cases,
        style=_look_of(found),
    )
    return {"report": str(page)}


def overview(
    project: Project,
    *,
    overlay: Overlays = (),
    set: Sets = (),  # noqa: A002
    folder: Annotated[str | None, "folder of the page, overview/<site> when unset"] = None,
    call: Call | None = None,
) -> dict[str, Any]:
    """Show what is known of a site before any solve: its maps, its records and its stations.

    Parameters
    ----------
    project : Project
        Project file, or the folder that holds project.toml.
    overlay : Overlays, optional
        Files laid over the project file.
    set : Sets, optional
        Assignments `key.path=value` laid over the project.
    folder : str | None, optional
        Folder of the page, `overview/<site>` when None.
    call : Call | None, optional
        Bounds, data root, stop flag and clock of the work, None for a local call that allows every
        host and path.

    Returns
    -------
    dict[str, Any]
        Key `overview`, the path that was written.
    """
    from hydromodpy.pipeline.overview import overview as write

    return {"overview": str(write(project_of(project, overlay, set), call, folder))}


def publish(
    runs: Annotated[list[str], "runs to publish together"],
    target: Annotated[str, "folder or archive to write"],
    *,
    archive: Annotated[str | None, "tar or zip"] = None,
    inputs: Annotated[bool, "take the input files their licence allows"] = True,
    force: Annotated[bool, "publish a run that is labelled failed"] = False,
) -> dict[str, Any]:
    """Write a folder that stands alone, with its metadata, ready for an archive like Zenodo.

    Parameters
    ----------
    runs : list[str]
        Runs to publish together.
    target : str
        Folder or archive to write.
    archive : str | None, optional
        `tar` or `zip`.
    inputs : bool, optional
        Take the input files their licence allows.
    force : bool, optional
        Publish a run that is labelled failed.

    Returns
    -------
    dict[str, Any]
        Key `published`, the path that was written.
    """
    from hydromodpy.runs.publish import publish as write

    found = [run_of(r) for r in runs]
    return {"published": str(write(found, target, inputs=inputs, archive=archive, force=force))}


def privacy(
    run: Annotated[str, "run or published folder"],
    *,
    clean: Annotated[bool, "also remove what the list names"] = False,
) -> list[str]:
    """List what a folder says of the machine and of the person: paths, hosts, names, secrets.

    Parameters
    ----------
    run : str
        Run or published folder.
    clean : bool, optional
        Also remove what the list names.

    Returns
    -------
    list[str]
        One sentence per finding.
    """
    from hydromodpy.runs import privacy

    folder = Path(run).expanduser()
    if not folder.is_dir():
        folder = run_of(run).path
    if clean:
        privacy.clean(folder)
    return privacy.privacy(folder)


def verify(published: Annotated[str, "published folder"]) -> dict[str, Any]:
    """Check that a published folder is whole and holds every input its runs read.

    Parameters
    ----------
    published : str
        Published folder.

    Returns
    -------
    dict[str, Any]
        Keys `published` and `whole`.

    Raises
    ------
    StoreError
        When the folder has problems.
    """
    from hydromodpy.runs.publish import verify as check_folder

    problems = check_folder(published)
    if problems:
        raise StoreError(
            f"{published} has {len(problems)} problem(s), publish it again: {'; '.join(problems)}",
            code="E800",
        )
    return {"published": published, "whole": True}


# -- keep -------------------------------------------------------------------------------------


def trash(
    run: Annotated[str | None, "run to put away, nothing to list the trash"] = None,
    *,
    restore: Annotated[bool, "take the run back from the trash"] = False,
    empty: Annotated[bool, "delete what the trash holds"] = False,
    force: Annotated[bool, "also a run another one starts from"] = False,
    root: Annotated[str, "folder of the project"] = ".",
) -> Any:
    """Put a run in the trash of its project, take it back, or empty the trash.

    Parameters
    ----------
    run : str | None, optional
        Run to put away, None lists the trash.
    restore : bool, optional
        Take the run back from the trash.
    empty : bool, optional
        Delete what the trash holds.
    force : bool, optional
        Also trash a run another one starts from.
    root : str, optional
        Folder of the project.

    Returns
    -------
    Any
        Names of the deleted runs, table of the trash, or the new or restored folder of the run.
    """
    from hydromodpy.runs import catalog

    if empty:
        return catalog.empty_trash(root)
    if run is None:
        return catalog.trashed(root)
    if restore:
        # the trash keeps the name, not the folder: `small_v2`, not `runs/small_v2@<stamp>`
        return {"run": str(catalog.restore(root, Path(str(run)).name))}
    return {"trash": str(catalog.trash(run_of(run, Path(root)), force=force))}


def purge(
    run: RunPath,
    names: Annotated[list[str], 'fields to delete, or "solver"; budget_* takes them all'],
) -> dict[str, Any]:
    """Free the disk of a run: the fields named go, its mesh, tables and final state stay.

    Parameters
    ----------
    run : RunPath
        Folder of a run, or its name in the current folder for its last version.
    names : list[str]
        Fields to delete, or `solver`. A pattern such as `budget_*` takes them all.

    Returns
    -------
    dict[str, Any]
        Keys `run` (its folder) and `freed_bytes`.
    """
    from hydromodpy.runs import catalog

    found = run_of(run)
    return {"run": str(found.path), "freed_bytes": catalog.purge(found, names)}


def clean(
    root: Annotated[str, "folder of the project"] = ".",
    *,
    solver_files_days: Annotated[int, "age of the solver files that go"] = 30,
    trash_days: Annotated[int, "age of the trashed runs that go"] = 30,
    data_days: Annotated[
        int | None, "also the fetched data older than this that no run cites"
    ] = None,
    dry_run: Annotated[bool, "list what would go, delete nothing"] = False,
    call: Call | None = None,
) -> Any:
    """Free the disk of a project: old solver files, old trash, and the old data when asked.

    The folder of the data may serve other projects, so its files stay unless `data_days` is given.
    What a run of this project or its lockfile cites always stays.

    Parameters
    ----------
    root : str, optional
        Folder of the project.
    solver_files_days : int, optional
        Age in days of the solver files that go.
    trash_days : int, optional
        Age in days of the trashed runs that go.
    data_days : int | None, optional
        Also remove the fetched data older than this, in days, that no run cites.
    dry_run : bool, optional
        List what would go, delete nothing.
    call : Call | None, optional
        Bounds, data root, stop flag and clock of the work, None for a local call that allows every
        host and path.

    Returns
    -------
    Any
        One row per thing that goes, with its size.
    """
    import pandas as pd

    from hydromodpy.data.cache import prune
    from hydromodpy.data.lock import lockfile_path, read_inputs
    from hydromodpy.runs import catalog

    out = catalog.collect(
        root, solver_files_days=solver_files_days, trash_days=trash_days, dry_run=dry_run
    )
    if data_days is None:
        return out
    lockfile = lockfile_path(root)
    locked = read_inputs(lockfile) if lockfile.is_file() else []
    keep = catalog.cited(root) | {row.sha256 for row in locked if row.sha256}
    data_root = (call or Call.local(root)).data_root
    seen = prune(data_root, keep=keep, older_than_days=data_days, dry_run=True)
    rows = [("data", str(p), p.stat().st_size if p.is_file() else 0) for p in seen.removed]
    if not dry_run:
        prune(data_root, keep=keep, older_than_days=data_days, delete_files=True)
    return pd.concat([out, pd.DataFrame(rows, columns=out.columns)], ignore_index=True)


# -- start ------------------------------------------------------------------------------------


def init(
    folder: Annotated[str, "folder of the new project"] = ".",
    *,
    start: Annotated[str | None, "file to start from: synthetic (the default), dem, france"] = None,
    example: Annotated[str | None, "name of an example, `hmp example` lists them"] = None,
    call: Call | None = None,
) -> dict[str, Any]:
    """Write a project file to start from, or a copy of an example.

    Parameters
    ----------
    folder : str, optional
        Folder of the new project.
    start : str | None, optional
        File to start from: synthetic (the default), dem or france.
    example : str | None, optional
        Name of an example to copy, `hmp example` lists them.
    call : Call | None, optional
        Bounds, data root, stop flag and clock of the work, None for a local call that allows every
        host and path.

    Returns
    -------
    dict[str, Any]
        Key `project`, the written project file or the folder of the copied example.

    Raises
    ------
    UsageError
        When both `start` and `example` are given.
    """
    from hydromodpy.api.examples import install, starter

    if start and example:
        raise UsageError(
            "--start writes one file and --example copies a folder, keep one", code="E001"
        )
    if example:
        return {"project": str(install(example, Path(folder), call))}
    path = starter(Path(folder), start or "synthetic")
    return {"project": str(path)}


def example(
    name: Annotated[str | None, "example to describe"] = None, *, call: Call | None = None
) -> Any:
    """List the examples, or say what one shows.

    Parameters
    ----------
    name : str | None, optional
        Example to describe, None lists them.
    call : Call | None, optional
        Bounds, data root, stop flag and clock of the work, None for a local call that allows every
        host and path.

    Returns
    -------
    Any
        List of the examples, or the description of one.
    """
    from hydromodpy.api.examples import describe, examples

    return examples(call) if name is None else describe(name, call)


def explain(
    key: Annotated[str, "dotted key, model.K or solver.complexity"],
    *,
    project: Annotated[str | None, "project file, to say who wrote the key"] = None,
) -> dict[str, Any]:
    """Say what a key of a project file means: its unit, its form, its default, its origin.

    Parameters
    ----------
    key : str
        Dotted key, such as model.K or solver.complexity.
    project : str | None, optional
        Project file, to say who wrote the key.

    Returns
    -------
    dict[str, Any]
        Description, form, default and author of the key.
    """
    from hydromodpy.config.explain import explain as describe

    return describe(key, project_of(project) if project else None)


def config(
    project: Project,
    *,
    overlay: Overlays = (),
    set: Sets = (),  # noqa: A002
    upgrade: Annotated[bool, "write the file in the names of today, beside it"] = False,
) -> str:
    """Print the project once its files are laid over one another, with the origin of each key.

    Parameters
    ----------
    project : Project
        Project file, or the folder that holds project.toml.
    overlay : Overlays, optional
        Files laid over the project file.
    set : Sets, optional
        Assignments `key.path=value` laid over the project.
    upgrade : bool, optional
        Write the file in the names of today, beside it.

    Returns
    -------
    str
        Text of the project, or what the upgrade did.
    """
    from hydromodpy.config.explain import upgrade as rewritten
    from hydromodpy.config.write import project_text
    from hydromodpy.io import atomic_write_text

    if not upgrade:
        return project_text(project_of(project, overlay, set))
    source = project_file(project)
    text, said = rewritten(source)
    target = source.with_name(f"{source.stem}_upgraded.toml")
    atomic_write_text(target, text)
    return "\n".join([f"written in {target}", *said])


def schema() -> dict[str, Any]:
    """The JSON schema of a project file, for an editor or a form.

    Returns
    -------
    dict[str, Any]
        The JSON schema.
    """
    from hydromodpy.config.schema import json_schema

    return json_schema()


def lock(
    project: Project,
    *,
    check: Annotated[bool, "compare it with the files on disk, and write nothing"] = False,
    overlay: Overlays = (),
    set: Sets = (),  # noqa: A002
    call: Call | None = None,
) -> dict[str, Any]:
    """Write hydromodpy.lock: the digest of each input, so a frozen run reads the same data.

    Parameters
    ----------
    project : Project
        Project file, or the folder that holds project.toml.
    check : bool, optional
        Compare the lock with the files on disk, and write nothing.
    overlay : Overlays, optional
        Files laid over the project file.
    set : Sets, optional
        Assignments `key.path=value` laid over the project.
    call : Call | None, optional
        Bounds, data root, stop flag and clock of the work, None for a local call that allows every
        host and path.

    Returns
    -------
    dict[str, Any]
        Key `lock`, the path of the lockfile.
    """
    from hydromodpy.data.lock import check_project, lock_project, lockfile_path

    loaded = project_of(project, overlay, set)
    path = lockfile_path(loaded.root)
    data_root = loaded.call(call).data_root
    if check:
        check_project(path, data_root, data=loaded.data, project_root=loaded.root)
    else:
        lock_project(path, data_root, data=loaded.data, project_root=loaded.root)
    return {"lock": str(path)}


def doctor(root: Annotated[str, "folder of the project"] = ".") -> list[dict[str, Any]]:
    """Look at the installation and at the runs of a project, one line per check.

    Parameters
    ----------
    root : str, optional
        Folder of the project.

    Returns
    -------
    list[dict[str, Any]]
        One row per check, as given by `api.doctor.checks`.
    """
    from hydromodpy.api.doctor import checks

    return checks(Path(root))


def install_binaries(
    *, force: Annotated[bool, "download them again"] = False, call: Call | None = None
) -> dict[str, str]:
    """Download the MODFLOW executables.

    Parameters
    ----------
    force : bool, optional
        Download the executables again.
    call : Call | None, optional
        Bounds, data root, stop flag and clock of the work, None for a local call that allows every
        host and path.

    Returns
    -------
    dict[str, str]
        File name -> path of each installed file.
    """
    from hydromodpy.api.binaries import install

    return {name: str(path) for name, path in install(call, force=force).items()}


VERBS = {
    "run": run,
    "check": check,
    "campaign": campaign,
    "calibrate": calibrate,
    "promote": promote,
    "spinup": spinup,
    "replay": replay,
    "stop": stop,
    "status": status,
    "show": show,
    "compare": compare,
    "query": query,
    "figure": figure,
    "report": report,
    "overview": overview,
    "export": export,
    "publish": publish,
    "verify": verify,
    "privacy": privacy,
    "trash": trash,
    "purge": purge,
    "clean": clean,
    "init": init,
    "example": example,
    "config": config,
    "explain": explain,
    "schema": schema,
    "lock": lock,
    "doctor": doctor,
    "install-binaries": install_binaries,
}
"""Verb of the command line -> the function that does it."""
