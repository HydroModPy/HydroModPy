"""Play one model on many catchments: one process per case, a table of results.

    table = campaign.run(sites, "project.toml", name="k_sy")

A case is a Project, a project file or a function `case(site, call) -> Run | Project | None`.
Each one is played in its own process (`case.py`) with one thread of linear algebra. The number
of processes is bounded by the CPUs (`parallel`) and by the memory (`memory_per_case`, else the
largest peak of the cases that ended). A failure is a row with its error. Ctrl-C stops all the
cases, and the next call plays the ones that did not end.

A second call plays only what is missing or changed: the record of a case holds the digest of
what it depends on, so a done case costs milliseconds.

The result table holds the columns of the sites plus `run`, `status`, `label`, `error`,
`seconds`, the polygon of the catchment and its area, the scores and the parameters of the run.
It is written in `campaigns/<name>.parquet` and `.gpkg` of the project after each case. Each
window of `[[sites.windows]]` adds the scores of the runs on its days, read from the sealed runs,
so a new window solves nothing again.
"""

from __future__ import annotations

import os
import pickle
import re
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from hydromodpy.call import Call, check_stop
from hydromodpy.config.figures import FiguresOptions
from hydromodpy.config.load import keys_of, laid_over, project_of
from hydromodpy.config.load import read as read_project
from hydromodpy.config.schema import Document, ProjectBase
from hydromodpy.config.sites import SitesOptions, WindowOptions
from hydromodpy.config.write import tables_of
from hydromodpy.errors import ConfigError, DisplayError, UsageError
from hydromodpy.events import count, doing, note, warn
from hydromodpy.pipeline.figures import draw_asked, write_report
from hydromodpy.pipeline.run import refuse_another_mode
from hydromodpy.pipeline.trial import with_values
from hydromodpy.platform import ONE_THREAD, group_options, kill_process_tree
from hydromodpy.runs.export import check_destinations
from hydromodpy.runs.folder import sealed
from hydromodpy.runs.run import open as open_run
from hydromodpy.runs.zarr_store import Study

from .case import Case, CaseFunction, Job, digest_of, record_of, stamps_of, window_scores
from .sites import MISSING_COLUMN, SITE, make_table, points_of, read, table, values_of, write

INSIDE = "HMP_CAMPAIGN_CASE"
"""Set in the environment of a case, so a script that starts a campaign when it is loaded is refused."""

TELL_S = 0.5
"""Seconds between two looks at what the running cases print."""

STOP_S = 20.0
"""How long a stopped case may take to close its run before it is killed."""


@dataclass(frozen=True)
class Campaign:
    """Every job of a campaign, in the order of the table.

    Parameters
    ----------
    name : str
        Name of the campaign.
    root : Path
        Project folder.
    sites : Any
        Sites table, one row per catchment.
    jobs : list[Job]
        One job per site and case, from `campaign.run._jobs_of`.
    study : Any
        The [study] section of the project, None for none.
    parallel : int | None, optional
        Largest number of processes, None for the number of CPUs.
    memory_per_case : float | None, optional
        Memory of one case, in bytes, None to take the largest peak of the ended cases.
    figures : FiguresOptions, optional
        The [figures] section of the project.
    windows : tuple[WindowOptions, ...], optional
        Windows of days the runs are scored on again, from `[[sites.windows]]`.
    """

    name: str
    root: Path
    sites: Any  # GeoDataFrame
    jobs: list[Job]
    study: Any
    parallel: int | None = None
    memory_per_case: float | None = None  # bytes
    figures: FiguresOptions = field(default_factory=FiguresOptions)
    windows: tuple[WindowOptions, ...] = ()  # days the runs are scored on again


# -- what is played ------------------------------------------------------------------------------


def _project_alone(document: Document) -> Document:
    """The tables a run reads: `[sites]` is the campaign.

    Parameters
    ----------
    document : Document
        Tables of a project. From `config.load.read` or set in `campaign.run.document_of`.

    Returns
    -------
    Document
        The same tables without `sites`.
    """
    values = {key: value for key, value in document.values.items() if key != "sites"}
    return Document(document.root, values, document.origins)


def document_of(project: ProjectBase) -> Document:
    """The tables of a project, without its `[sites]`.

    Parameters
    ----------
    project : ProjectBase
        Project to turn into its tables.

    Returns
    -------
    Document
        Tables of the project.
    """
    return _project_alone(Document(project.root, tables_of(project), {}))


def _case_of(case: Any) -> Case:
    """The `case` argument of `run`.

    Parameters
    ----------
    case : Any
        A project file, a Project or a function `case(site, call)`.

    Returns
    -------
    Case
        Case of the campaign.

    Raises
    ------
    ConfigError
        When `case` is none of these.
    """
    if isinstance(case, str | Path):
        return Case(None, project=_project_alone(read_project(Path(case).expanduser())))
    if isinstance(case, ProjectBase):
        return Case(None, project=document_of(case))
    if callable(case):
        return Case(None, function=CaseFunction.of(case))
    raise ConfigError(
        "a case is a project file, a Project or a function case(site, call), "
        f"not a {type(case).__name__}",
        code="E101",
    )


def _cases_of(project: ProjectBase, options: SitesOptions) -> list[Case]:
    """The cases of `[sites]`: the project, with the files and the values of each case over it.

    Parameters
    ----------
    project : ProjectBase
        Project with [sites]. From `api.verbs.project_of`.
    options : SitesOptions
        The [sites] section of the project. From `api.verbs.project_of`.

    Returns
    -------
    list[Case]
        Cases of [sites], of its design, or the project alone.
    """
    document = document_of(project)
    if options.cases:
        return [
            Case(
                name,
                project=laid_over(document, tuple(project.root / b for b in case.base), case.set),
            )
            for name, case in options.cases.items()
        ]
    if options.design is not None:
        return [
            Case(f"d{k}", project=with_values(document, point))
            for k, point in enumerate(points_of(options.design))
        ]
    return [Case(None, project=document)]


def _chosen(sites, options: SitesOptions):
    """The rows of the table that `include` and `exclude` keep.

    Parameters
    ----------
    sites : geopandas.GeoDataFrame | pandas.DataFrame
        Sites table, from `campaign.sites.read`.
    options : SitesOptions
        The [sites] section of the project.

    Returns
    -------
    geopandas.GeoDataFrame | pandas.DataFrame
        Kept rows, with a new index.

    Raises
    ------
    ConfigError
        When `include` or `exclude` names an unknown site.
    """
    names = sites[SITE].astype(str)
    unknown = sorted({*options.include, *options.exclude} - set(names))
    if unknown:
        raise ConfigError(
            f"[sites] include or exclude names {', '.join(unknown)}, no such site in "
            f"{options.table}, check the names",
            code="E101",
        )
    kept = ~names.isin(options.exclude)
    if options.include:
        kept &= names.isin(options.include)
    return sites[kept].reset_index(drop=True)


def chosen_sites(project: ProjectBase, call: Call):
    """The rows of the table of `[sites]` that are played, its columns checked.

    The table is made first when `[sites.hubeau]` asks it and its file is not there.

    Parameters
    ----------
    project : ProjectBase
        Project with [sites].
    call : Call
        Bounds of the requests that make the table.

    Returns
    -------
    geopandas.GeoDataFrame | pandas.DataFrame
        Rows of the table that are played.

    Raises
    ------
    ConfigError
        When [sites.bind] names a column the table does not have.
    """
    options = project.sites
    make_table(project, call)
    sites = _chosen(read(project.root / options.table, project_crs=project.site.crs), options)
    unknown = sorted(set(options.bind) - set(map(str, sites.columns)))
    if unknown:
        raise ConfigError(
            f"[sites.bind] names {', '.join(unknown)}, no such column in {options.table}, it has "
            f"{', '.join(map(str, sites.columns))}",
            code="E101",
        )
    return sites


def _jobs_of(sites, cases: list[Case], *, call: Call, name: str, bind) -> list[Job]:
    """One job per site and case, with the digest of what it depends on.

    Parameters
    ----------
    sites : geopandas.GeoDataFrame | pandas.DataFrame
        Sites table. From `campaign.run.chosen_sites` or set in `campaign.run.run`.
    cases : list[Case]
        Cases to play on every site. From `campaign.run._cases_of` or set in `campaign.run.run`.
    call : Call
        Call of the campaign.
    name : str
        Name of the campaign, which names the folder of the records.
    bind : Mapping or None
        Column names mapped to dotted keys, from `[sites.bind]`, None for none.

    Returns
    -------
    list[Job]
        Jobs in the order of the sites, then of the cases.

    Raises
    ------
    ConfigError
        When every job is refused, two jobs have the same name, or a case and a column write the
        same key.
    """
    root = Path(call.root)
    jobs, refused = [], []
    for _, row in sites.iterrows():
        site = str(row[SITE])
        bound = values_of(row, bind=bind, folder=root / ".hmp" / "sites")
        for case in cases:
            run_name = site if case.label is None else f"{site}-{case.label}"
            values = {**bound, "run.name": run_name, "site.name": site}
            _refuse_two_values(case, bound)
            try:
                files = _files_of(case, row, values)
            except ConfigError as error:  # one wrong site is a failed case, its record says why
                files = []
                refused.append(error)
            jobs.append(
                Job(
                    name=run_name,
                    label=case.label,
                    row=row.to_dict(),
                    values=values,
                    case=case,
                    digest=digest_of(case, files, row, values),
                    record=root / ".hmp" / "campaign" / name / f"{run_name}.json",
                    root=root,
                    data_root=Path(call.data_root),
                    bounds=call.bounds,
                    lock=call.lock,
                )
            )
    if jobs and len(refused) == len(jobs):
        raise refused[0]
    names = [job.name for job in jobs]
    twice = sorted({n for n in names if names.count(n) > 1})
    if twice:
        raise ConfigError(
            f"two cases are both named {twice[0]}, a site and its case joined by '-': rename one",
            code="E101",
        )
    return jobs


def _refuse_two_values(case: Case, bound: dict[str, Any]) -> None:
    """Refuse a key that both a case, or a point of the design, and a column of the sites write.

    Parameters
    ----------
    case : Case
        Case to check. Set in `campaign.run._jobs_of`.
    bound : dict[str, Any]
        Dotted keys the row sets, from `campaign.sites.values_of`.

    Raises
    ------
    ConfigError
        When the case and a column write the same key.
    """
    if case.label is None:  # the project itself, which the columns are there to change
        return
    for key in bound:
        path = keys_of(key)
        if any(written[: len(path)] == path for written in case.project.origins):
            raise ConfigError(
                f"the case {case.label} and a column of the sites both write {key}, keep one",
                code="E101",
            )


def _files_of(case: Case, row, values: dict[str, Any]) -> list:
    """The stamps of the files one job reads: the ones of its project, or of its row.

    Parameters
    ----------
    case : Case
        Case of the job. Set in `campaign.run._jobs_of`.
    row : pandas.Series
        Row of the sites table. Set in `campaign.run._jobs_of`.
    values : dict[str, Any]
        Dotted keys the row sets, plus `run.name` and `site.name`. Set in `campaign.run._jobs_of`.

    Returns
    -------
    list
        Stamps of the files, from `campaign.case.stamps_of`.
    """
    if case.project is None:
        paths = [Path(v) for v in row if isinstance(v, str) and Path(v).is_absolute()]
        return stamps_of(paths, Path("/"))
    laid = laid_over(case.project, set=values)
    return stamps_of(project_of(laid), laid.root)


def campaign_of(project: ProjectBase, call: Call) -> Campaign:
    """The campaign a `[sites]` section writes.

    Parameters
    ----------
    project : ProjectBase
        Project with [sites]. From `api.verbs.project_of`.
    call : Call
        Call of the run.

    Returns
    -------
    Campaign
        Campaign with its jobs.

    Raises
    ------
    ConfigError
        When the project has no [sites].
    """
    options = project.sites
    if options is None:
        raise ConfigError(
            "the project has no [sites], write [sites] table = ... to play many catchments",
            code="E102",
        )
    refuse_another_mode(project)
    sites = chosen_sites(project, call)
    name = project.run.name
    return Campaign(
        name=name,
        root=Path(call.root),
        sites=sites,
        jobs=_jobs_of(sites, _cases_of(project, options), call=call, name=name, bind=options.bind),
        study=project.study,
        parallel=options.parallel,
        memory_per_case=options.memory_per_case,
        figures=project.figures,
        windows=tuple(options.windows),
    )


# -- the processes -------------------------------------------------------------------------------


def _available_bytes() -> float:
    """The memory the machine has free, unbounded when the system does not say.

    Returns
    -------
    float
        Free memory in bytes, infinite when the system does not say.
    """
    try:
        for line in Path("/proc/meminfo").read_text(encoding="ascii").splitlines():
            if line.startswith("MemAvailable:"):
                return float(line.split()[1]) * 2**10
    except OSError:  # no /proc on macOS and Windows
        pass
    return float("inf")


def _start(job: Job) -> subprocess.Popen:
    """Start the process of a job, which leads a group of its own and gets one thread.

    Parameters
    ----------
    job : Job
        Job to start, from `campaign.run._jobs_of`.

    Returns
    -------
    subprocess.Popen
        Process of the case.
    """
    folders = [job.case.function.folder] if job.case.function is not None else []
    path = os.pathsep.join([*folders, *(p or str(Path.cwd()) for p in sys.path)])
    job.record.unlink(missing_ok=True)
    words = words_of(job)
    words.parent.mkdir(parents=True, exist_ok=True)
    with words.open("wb") as file:
        process = subprocess.Popen(
            [sys.executable, "-c", "from hydromodpy.campaign.case import main; main()"],
            stdin=subprocess.PIPE,
            stdout=file,
            stderr=file,
            env={**os.environ, **ONE_THREAD, INSIDE: job.name, "PYTHONPATH": path},
            **group_options(),
        )
    try:
        pickle.dump(job, process.stdin)
        process.stdin.close()
    except BrokenPipeError:  # it died while starting: its exit code says so
        pass
    return process


def words_of(job: Job) -> Path:
    """The file of all a case prints: its steps, and the last words of a process that dies.

    Parameters
    ----------
    job : Job
        Job of the case, from `campaign.run._jobs_of`.

    Returns
    -------
    Path
        Path of the log beside the record.
    """
    return job.record.with_suffix(".log")


def last_word(job: Job) -> str:
    """The last line a case printed, without the date that a line of its steps starts with.

    Parameters
    ----------
    job : Job
        Job of the case, from `campaign.run._jobs_of`.

    Returns
    -------
    str
        Last line without its date, empty when the log cannot be read.
    """
    try:
        last = words_of(job).read_text(errors="replace").strip().rpartition("\n")[2]
    except OSError:
        return ""
    return re.sub(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ ", "", last)


def _stop(processes: list[subprocess.Popen]) -> None:
    """Ask the cases to close their runs, and kill the ones that do not.

    Parameters
    ----------
    processes : list[subprocess.Popen]
        Processes of the running cases, from `campaign.run._start`.
    """
    for process in processes:
        process.terminate()
    end = time.monotonic() + STOP_S
    for process in processes:
        try:
            process.wait(max(0.0, end - time.monotonic()))
        except subprocess.TimeoutExpired:
            kill_process_tree(process.pid)


def _play_all(campaign: Campaign, pending: list[Job], call: Call, ended: Callable) -> None:
    """Play the jobs within the CPUs and the memory, `ended(job, record)` after each one.

    Parameters
    ----------
    campaign : Campaign
        Campaign, whose `parallel` and `memory_per_case` bound the processes. From
        `campaign.run.campaign_of` or set in `campaign.run.run`.
    pending : list[Job]
        Jobs to play. Set in `campaign.run._play`.
    call : Call
        Call of the campaign, whose stop flag is read. Set in `campaign.run.run` or
        `campaign.run.run_project`.
    ended : Callable
        Function called with each job and its record.
    """
    waiting = list(pending)
    workers = campaign.parallel or os.cpu_count() or 1
    room = _available_bytes()
    size = campaign.memory_per_case or 0.0
    running: dict[str, tuple[subprocess.Popen, Job]] = {}
    told = 0.0
    try:
        while waiting or running:
            check_stop(call)
            while (
                waiting
                and len(running) < workers
                and (not running or (len(running) + 1) * size <= room)
            ):
                job = waiting.pop(0)
                running[job.name] = (_start(job), job)
            for process, job in list(running.values()):
                if process.poll() is None:
                    continue
                del running[job.name]
                record = record_of(job) or {
                    "run": job.name,
                    "status": "failed",
                    "error": f"the process of the case died with code {process.returncode}, its last "
                    f"line is {last_word(job)!r}, see {words_of(job)}",
                }
                if campaign.memory_per_case is None:
                    size = max(size, (record.get("peak_mb") or 0.0) * 2**20)
                ended(job, record)
            if time.monotonic() - told > TELL_S:
                told = time.monotonic()
                over = len(pending) - len(waiting) - len(running)
                now = [f"{job.name:<16} {last_word(job)}" for _, job in running.values()]
                text = f"{over} of {len(pending)} cases"
                count(over, len(pending), text, under="\n".join(now))
            time.sleep(0.05)
    finally:
        _stop([process for process, _ in running.values()])


# -- the result table ----------------------------------------------------------------------------


def frame_of(campaign: Campaign, records: dict[str, dict]):
    """The result table: the columns of the sites, then what each case gave.

    Parameters
    ----------
    campaign : Campaign
        Campaign with its sites and jobs.
    records : dict[str, dict]
        Record of each ended case, by job name.

    Returns
    -------
    geopandas.GeoDataFrame
        Columns of the sites, then what each case gave.
    """
    import geopandas as gpd
    from shapely import from_wkb

    found = [{**r.get("scores", {}), **r.get("parameters", {})} for r in map(records.get, records)]
    measured = list(dict.fromkeys(key for values in found for key in values))
    several = any(job.label is not None for job in campaign.jobs)
    incomplete = any(r.get("missing") for r in records.values())
    # a table without coordinates is a plain DataFrame
    located = isinstance(campaign.sites, gpd.GeoDataFrame)
    shape = campaign.sites.geometry.name if located else None
    crs = campaign.sites.crs if located else None
    crs = crs or next((r["crs"] for r in records.values() if r.get("crs")), None)
    rows = []
    for job in campaign.jobs:
        record = records.get(job.name, {"run": job.name, "status": "pending"})
        values = {**record.get("scores", {}), **record.get("parameters", {})}
        polygon = record.get("catchment")
        rows.append(
            {
                # the run says which value it used, not the text of the sites table
                **{k: v for k, v in job.row.items() if k not in measured and k != shape},
                **({"case": job.label} if several else {}),
                "run": record["run"],
                **{k: record.get(k) for k in ("status", "label", "error", "seconds")},
                **({MISSING_COLUMN: ", ".join(record.get("missing") or ())} if incomplete else {}),
                "catchment_area": record.get("area"),
                **{key: values.get(key) for key in measured},
                "geometry": _brought(from_wkb(polygon), record.get("crs"), crs)
                if polygon
                else job.row.get(shape),
            }
        )
    return gpd.GeoDataFrame(rows, geometry="geometry", crs=crs)


def _brought(shape, given: str | None, wanted):
    """The catchment of a run in the CRS of the result table.

    Parameters
    ----------
    shape : shapely geometry
        Polygon of the catchment of a run. Set in `campaign.run.frame_of`.
    given : str | None
        CRS of the polygon, None when unknown. Set in `campaign.run.frame_of`.
    wanted : CRS or None
        CRS of the result table. Set in `campaign.run.frame_of`.

    Returns
    -------
    shapely geometry
        Polygon in the wanted CRS, unchanged when a CRS is None.
    """
    import geopandas as gpd

    if given is None or wanted is None:
        return shape
    return gpd.GeoSeries([shape], crs=given).to_crs(wanted).iloc[0]


def scored(campaign: Campaign, record: dict) -> dict:
    """The record of a case with the scores of its run on the windows of the campaign.

    Parameters
    ----------
    campaign : Campaign
        Campaign with its windows.
    record : dict
        Record of a case.

    Returns
    -------
    dict
        Record with the window scores added for a completed and sealed run.
    """
    if not campaign.windows or record["status"] != "completed":
        return record
    folder = campaign.root / "runs" / record["run"]
    if not sealed(folder):
        return record
    found = window_scores(open_run(folder), campaign.windows)
    return record | {"scores": record.get("scores", {}) | found}


def written(campaign: Campaign, records: dict[str, dict]):
    """The result table, once written in `campaigns/` of the project.

    Parameters
    ----------
    campaign : Campaign
        Campaign to write.
    records : dict[str, dict]
        Record of each ended case, by job name.

    Returns
    -------
    geopandas.GeoDataFrame
        Result table written as `.parquet` and `.gpkg`.
    """
    frame = frame_of(campaign, records)
    for suffix in ("parquet", "gpkg"):
        path = campaign.root / "campaigns" / f"{campaign.name}.{suffix}"
        write(frame, path, study=campaign.study)
    return frame


# -- the campaign --------------------------------------------------------------------------------


def _is_done(job: Job, record: dict | None) -> bool:
    """Tell whether a job needs no new play.

    Parameters
    ----------
    job : Job
        Job of the case. Set in `campaign.run._play`.
    record : dict | None
        Last record of the job, from `campaign.case.record_of`.

    Returns
    -------
    bool
        True when the record matches the digest, has no error and its run is sealed or skipped.
    """
    return (
        record is not None
        and record["status"] in ("completed", "skipped")
        and record["digest"] == job.digest
        and record.get("error") is None  # a figure of a complete case failed: it is drawn again
        and not record.get("missing")  # played again, the source may answer
        and (record["status"] == "skipped" or sealed(job.root / "runs" / record["run"]))
    )


def _play(campaign: Campaign, call: Call, on_case: Callable[[dict], None] | None = None):
    """Play the jobs that are not done, and give the result table.

    Parameters
    ----------
    campaign : Campaign
        Campaign to play. From `campaign.run.campaign_of` or set in `campaign.run.run`.
    call : Call
        Call of the campaign. Set in `campaign.run.run` or `campaign.run.run_project`.
    on_case : Callable[[dict], None] | None, optional
        Function called with the record of each case as it ends, None for none.

    Returns
    -------
    geopandas.GeoDataFrame
        Result table of the campaign.

    Raises
    ------
    DisplayError
        When the campaign is complete and a figure of a case is not drawn.
    UsageError
        When a case starts a campaign while it loads its script.
    """
    if INSIDE in os.environ:
        raise UsageError(
            f"the case {os.environ[INSIDE]} starts a campaign while it loads its script, put the "
            'call of campaign.run under `if __name__ == "__main__":`',
            code="E001",
        )
    cases = {id(job.case): job.case.project for job in campaign.jobs}
    asked = [case.values.get("export", []) for case in cases.values() if case is not None]
    targets = [t for tables in asked for one in tables for t in one.get("deliver_to") or ()]
    check_destinations(targets, call.root, call)  # once, and not once per case
    records = {job.name: record_of(job) for job in campaign.jobs}
    refused: list[ConfigError] = []  # windows, raised once every case is played

    def on_windows(record: dict) -> dict:
        """Add the window scores to a record and keep a refusal for the end.

        Parameters
        ----------
        record : dict
            Record of a case.

        Returns
        -------
        dict
            Record, unchanged when a window is refused.
        """
        try:
            return scored(campaign, record)
        except ConfigError as error:
            refused.append(error)
            return record

    done = {
        job.name: on_windows(records[job.name])
        for job in campaign.jobs
        if _is_done(job, records[job.name])
    }

    def ended(job: Job, record: dict) -> None:
        """Keep the record of an ended case and write the result table.

        Parameters
        ----------
        job : Job
            Job that ended.
        record : dict
            Its record.
        """
        done[job.name] = on_windows(record)
        written(campaign, done)
        if record["status"] in ("failed", "stopped"):
            warn(f"{record['run']}: {record['error']}")
        for kind, why in (record.get("missing") or {}).items():
            warn(f"{record['run']} has no {kind}: {why}")
        if on_case is not None:
            on_case(record)

    pending = [job for job in campaign.jobs if job.name not in done]
    with doing(call, "cases"):
        _play_all(campaign, pending, call, ended)
        lost = sum(done[job.name]["status"] in ("failed", "stopped") for job in pending)
        note(f"played: {len(pending)}, failed: {lost}, done before: {len(done) - len(pending)}")
    frame = written(campaign, done)
    if refused:
        raise refused[0]
    folder = campaign.root / "campaigns" / campaign.name
    draw_asked(campaign.figures, "sites", frame, folder)
    write_report(campaign.figures, frame, folder)
    undrawn = [r for r in done.values() if r["status"] == "completed" and r.get("error")]
    if undrawn:
        raise DisplayError(
            f"the campaign is complete, a figure of {len(undrawn)} cases is not drawn, first "
            f"{undrawn[0]['run']}: {undrawn[0]['error']}",
            code="E700",
        )
    return frame


def run(
    sites,
    case,
    call: Call | None = None,
    *,
    parallel: int | None = None,
    name: str = "campaign",
    on_case: Callable[[dict], None] | None = None,
):
    """Play one case on every site of a table, and give the result table as a GeoDataFrame.

    `sites` is a GeoDataFrame or the path of one. `case` is a Project, a project file, or a
    function `case(site, call)` that returns a Run, a Project or None. The run of a site is
    named after it, in `runs/` of the project of the case, or of the current folder for a
    function. `on_case` sees the record of each case as it ends.

    Parameters
    ----------
    sites : geopandas.GeoDataFrame | pandas.DataFrame | str | Path
        Sites table or its file.
    case : ProjectBase | str | Path | Callable
        Project, project file or function `case(site, call)`.
    call : Call | None, optional
        Call of the campaign, None for a local one in the folder of the project of the case, else
        the current folder.
    parallel : int | None, optional
        Largest number of processes, None for the number of CPUs.
    name : str, optional
        Name of the campaign.
    on_case : Callable[[dict], None] | None, optional
        Function called with the record of each case as it ends.

    Returns
    -------
    geopandas.GeoDataFrame
        Result table of the campaign.
    """
    one = _case_of(case)
    written = one.project.values if one.project is not None else {}
    crs = written.get("site", {}).get("crs")
    from_file = isinstance(sites, str | Path)
    sites = read(sites, project_crs=crs) if from_file else table(sites, project_crs=crs)
    if call is None:
        call = Call.local(one.project.root if one.project is not None else Path.cwd())
    campaign = Campaign(
        name=name,
        root=Path(call.root),
        sites=sites,
        jobs=_jobs_of(sites, [one], call=call, name=name, bind=None),
        study=Study.model_validate(written["study"]) if "study" in written else None,
        figures=FiguresOptions.model_validate(written.get("figures", {})),
        parallel=parallel,
    )
    return _play(campaign, call, on_case)


def run_project(
    project: ProjectBase, call: Call | None = None, on_case: Callable[[dict], None] | None = None
):
    """Play the `[sites]` of a project, and give the result table as a GeoDataFrame.

    The run of a site is named `<site>`, or `<site>-<case>` when the section has cases or a design.

    Parameters
    ----------
    project : ProjectBase
        Project with [sites]. From `api.verbs.project_of`.
    call : Call | None, optional
        Call of the run, None to let `config.schema.ProjectBase.call` build one.
    on_case : Callable[[dict], None] | None, optional
        Function called with the record of each case as it ends.

    Returns
    -------
    geopandas.GeoDataFrame
        Result table of the campaign.
    """
    call = project.call(call)
    return _play(campaign_of(project, call), call, on_case)
