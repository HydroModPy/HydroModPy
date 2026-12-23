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

PROJECT_FILE = "project.toml"

Project = Annotated[str, "project file, or the folder that holds project.toml"]
RunPath = Annotated[str, "folder of a run, or its name in the current folder for its last version"]
Overlays = Annotated[list[str], "file laid over the project, may be repeated"]
Sets = Annotated[list[str], "key.path=value laid over the project, may be repeated"]


# -- what a path names ------------------------------------------------------------------------


def project_file(path: str | Path) -> Path:
    """The project file a path names."""
    file = Path(path).expanduser()
    file = file / PROJECT_FILE if file.is_dir() else file
    if not file.is_file():
        raise NotFoundError(f"no project file at {file}, `hmp init` writes one", code="E823")
    return file.resolve()


def project_of(path: str | Path, overlay: list[str] = (), set: list[str] = ()) -> ProjectBase:  # noqa: A002
    """The project a path names, with its overlays and its values."""
    return load(project_file(path), tuple(overlay), read_assignments(set))


def run_of(path: str | Path, root: Path | None = None) -> Run:
    """The run a path or a name names."""
    given = Path(path).expanduser()
    if given.is_dir() and (given / "outcome.json").is_file():
        return reader.open(given)
    if given.is_absolute() or given.name != str(given):
        raise NotFoundError(
            f"no run folder at {given}, a run is `runs/<name>` or its name", code="E002"
        )
    return reader.named(root or Path.cwd(), given.name)


def open(path: Annotated[str, "project file or run folder"]) -> ProjectBase | Run:  # noqa: A001
    """Open what a path names: a run, or a project."""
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
    until: Annotated[str | None, "stop after this step: site, data, mesh, model"] = None,
    call: Call | None = None,
) -> dict[str, Any]:
    """Run a project file and give its run."""
    from hydromodpy.pipeline.prepare import prepare
    from hydromodpy.pipeline.run import run as play

    loaded = project_of(project, overlay, set)
    call = loaded.call(call)
    if loaded.sites is not None:
        raise UsageError(f"{project} has a [sites] table, play it with `hmp campaign`", code="E001")
    if until is not None:
        prepared = prepare(loaded, call, until=until)
        cells = prepared.grid.n_cells if prepared.grid is not None else None
        return {"prepared": until, "cells": cells, "root": str(call.root)}
    return described(play(loaded, call, force=force, resume=resume))


def check(
    project: Project,
    *,
    inputs: Annotated[bool, "also read the data and build the model, solve nothing"] = False,
    overlay: Overlays = (),
    set: Sets = (),  # noqa: A002
    call: Call | None = None,
) -> dict[str, Any]:
    """Read a project file and say whether it holds together, without solving anything."""
    from hydromodpy.pipeline.site import check_dem_file

    loaded = project_of(project, overlay, set)
    check_dem_file(loaded, loaded.call(call))
    said = {"project": str(project_file(project)), "run": loaded.run.name, "valid": True}
    if inputs:
        from hydromodpy.pipeline.prepare import prepare

        model = prepare(loaded, call).model
        said |= {"faces": model.ground.size, "periods": model.time.ends.size}
    return said


def spinup(
    project: Project,
    *,
    overlay: Overlays = (),
    set: Sets = (),  # noqa: A002
    call: Call | None = None,
) -> pd.DataFrame:
    """Play the window of a project again and again until its first head settles."""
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
    """Play a project on every site of its [sites] table, and give the table of the results."""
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
    """What a session found, in one flat table."""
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
    """Make a run of one trial of a calibration."""
    from hydromodpy.pipeline.calibrate import promote as play

    return described(play(open_session(session), trial, phase=phase, site=site, call=call))


def replay(
    run: RunPath,
    *,
    strict: Annotated[bool, "fail when a field differs at all"] = False,
    call: Call | None = None,
) -> dict[str, Any]:
    """Compute a run again from what its folder keeps, and compare the two."""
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
    """Ask a run or a calibration that is being solved to stop at its next step."""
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
    """What a run is, in one flat table."""
    from hydromodpy.runs.label import label

    outcome, judged = run.outcome(), label(run)
    return {
        "run": str(run.path),
        "run_id": run.run_id,
        "status": run.status,
        "label": judged.name,
        "reason": judged.reason,
        "started": outcome["started_at"],
        "ended": outcome["ended_at"],
        "error": outcome["error"],
    }


def status(
    root: Annotated[str, "folder of the project"] = ".",
    *,
    name: Annotated[str | None, "name of the runs, without their version"] = None,
    label: Annotated[str | None, "failed, exploratory, calibrated or evaluated"] = None,
) -> pd.DataFrame:
    """List the runs of a project, the newest first."""
    from hydromodpy.runs import catalog

    return catalog.table(catalog.find(root, name=name, label=label))


def show(
    run: RunPath,
    what: Annotated[str | None, "field, series, table, `fields`, `profile` or `config`"] = None,
    *,
    station: Annotated[str | None, "station of a series"] = None,
    time: Annotated[str | None, "date of a field, its last one when unset"] = None,
) -> Any:
    """Show a run: what it is, or one of its fields, series and tables."""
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
    """Say what differs between runs: their options, their version, their scores, their budget."""
    from hydromodpy.runs import catalog

    found = [run_of(r) for r in runs]
    if field is None:

        def values_of(one: Run) -> dict:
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
    """Ask the tables of every completed run at once, in SQL."""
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
    list: Annotated[bool, "say what the run can export, and write nothing"] = False,  # noqa: A002
    call: Call | None = None,
) -> Any:
    """Write a field, a series or a table of a run in a file."""
    from hydromodpy.runs.export import ExportOptions, available
    from hydromodpy.runs.export import export as write

    given = {
        k: v for k, v in locals().items() if k in ExportOptions.model_fields and v not in (None, ())
    }
    if zone_id is not None:
        given["space"] = {"path": space, "zone_id": zone_id}
    found = run_of(run)
    if list or not variable:
        return available(found)
    return [str(file) for file in write(found, given, call)]


def subject_named(path: str | Path) -> Any:
    """What a figure or a report is about: a run, a calibration session or a table of sites."""
    given = Path(path).expanduser()
    if (given / "session.json").is_file():
        return open_session(given)
    from hydromodpy.campaign.sites import TABLES, read_results

    if given.suffix.lower() in TABLES and not given.is_dir():
        return read_results(given)
    return run_of(path)


def _figures_of(subject: Any) -> dict[str, Any]:
    """The `[figures]` recorded with a run or a session, empty elsewhere."""
    recorded = getattr(subject, "path", None) and subject.path / "config.toml"
    if not recorded or not recorded.is_file():
        return {}
    return tomllib.loads(recorded.read_text(encoding="utf-8")).get("figures", {})


def _look_of(subject: Any) -> Any:
    """The `[figures.style]` recorded with a run or a session, the default one elsewhere."""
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
    """Draw a figure of a run, a calibration or a campaign, or list the ones there are."""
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
    """Write the report of a run, a calibration or a campaign: one HTML page with its figures."""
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
    """Show what is known of a site before any solve: its maps, its records and its stations."""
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
    """Write a folder that stands alone, with its metadata, ready for an archive like Zenodo."""
    from hydromodpy.runs.publish import publish as write

    found = [run_of(r) for r in runs]
    return {"published": str(write(found, target, inputs=inputs, archive=archive, force=force))}


def privacy(
    run: Annotated[str, "run or published folder"],
    *,
    clean: Annotated[bool, "also remove what the list names"] = False,
) -> list[str]:
    """List what a folder says of the machine and of the person: paths, hosts, names, secrets."""
    from hydromodpy.runs import privacy

    folder = Path(run).expanduser()
    if not folder.is_dir():
        folder = run_of(run).path
    if clean:
        privacy.clean(folder)
    return privacy.privacy(folder)


def verify(published: Annotated[str, "published folder"]) -> dict[str, Any]:
    """Check that a published folder is whole and holds every input its runs read."""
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
    """Put a run in the trash of its project, take it back, or empty the trash."""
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
    """Free the disk of a run: the fields named go, its mesh, tables and final state stay."""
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
    """Write a project file to start from, or a copy of an example."""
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
    """List the examples, or say what one shows."""
    from hydromodpy.api.examples import describe, examples

    return examples(call) if name is None else describe(name, call)


def explain(
    key: Annotated[str, "dotted key, model.K or solver.complexity"],
    *,
    project: Annotated[str | None, "project file, to say who wrote the key"] = None,
) -> dict[str, Any]:
    """Say what a key of a project file means: its unit, its form, its default, its origin."""
    from hydromodpy.config.explain import explain as describe

    return describe(key, project_of(project) if project else None)


def config(
    project: Project,
    *,
    overlay: Overlays = (),
    set: Sets = (),  # noqa: A002
    upgrade: Annotated[bool, "write the file in the names of today, beside it"] = False,
) -> str:
    """Print the project once its files are laid over one another, with the origin of each key."""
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
    """The JSON schema of a project file, for an editor or a form."""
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
    """Write hydromodpy.lock: the digest of each input, so a frozen run reads the same data."""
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
    """Look at the installation and at the runs of a project, one line per check."""
    from hydromodpy.api.doctor import checks

    return checks(Path(root))


def install_binaries(
    *, force: Annotated[bool, "download them again"] = False, call: Call | None = None
) -> dict[str, str]:
    """Download the MODFLOW executables."""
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
