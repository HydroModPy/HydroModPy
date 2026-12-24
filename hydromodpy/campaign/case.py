"""One case of a campaign: a project on one site, played in a process of its own.

The process (`main`) holds one run, so a segfault or a memory error stops one case and nothing else.
What came out is a record, `.hmp/campaign/<campaign>/<case>.json`: the status, the error, the
scores, the parameters and the polygon of the catchment. A failure is a record too. The record
keeps the digest of what the case depends on, which is how a campaign knows what is done.
"""

from __future__ import annotations

import importlib
import inspect
import json
import pickle
import runpy
import sys
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from hydromodpy.calibration.targets import OBSERVED
from hydromodpy.call import Bounds, Call, Clock, check_stop
from hydromodpy.config.figures import FiguresOptions
from hydromodpy.config.load import laid_over, project_of
from hydromodpy.config.schema import Document, ProjectBase, project_class
from hydromodpy.config.sites import WindowOptions
from hydromodpy.errors import (
    ConfigError,
    DisplayError,
    NotFoundError,
    PipelineError,
    ResultsError,
)
from hydromodpy.events import Lines, logged, to_stream, warn
from hydromodpy.io import atomic_write_text, sha256_value
from hydromodpy.options import field_at
from hydromodpy.pipeline.figures import draw_run
from hydromodpy.platform import terminate_as_interrupt
from hydromodpy.runs.folder import log_of
from hydromodpy.runs.identity import files_named, source_digest
from hydromodpy.runs.run import Run
from hydromodpy.runs.score import outputs_of_run, steps_in
from hydromodpy.scoring import METRICS

RECORD_SCHEMA = "hydromodpy.campaign_case.v1"
"""The schema id of the record of a case."""


TWIN_S = 1.0
"""Seconds between two looks at a case that computes the same solution."""


@dataclass(frozen=True)
class CaseFunction:
    """A function `case(site, call)` of a script, by its address: the process of a case loads it.

    Parameters
    ----------
    file : str
        Path of the script or module that defines the function.
    module : str
        Name of its module, `__main__` for a script.
    name : str
        Qualified name of the function.
    source : str
        Source text of the function, part of the digest of a case.
    """

    file: str
    module: str
    name: str
    source: str

    @classmethod
    def of(cls, function: Callable) -> CaseFunction:
        """Take the address of a case function.

        Parameters
        ----------
        function : Callable
            Function `case(site, call)` written at the top of a script or a module.

        Returns
        -------
        CaseFunction
            Address of the function.

        Raises
        ------
        ConfigError
            When the function is written inside another one.
        """
        name = function.__qualname__
        if "<" in name:
            raise ConfigError(
                f"the case function {name} is written inside another one, write it at the top of "
                "a script, each case loads it in its own process",
                code="E101",
            )
        file = inspect.getsourcefile(function)
        return cls(
            str(Path(file).resolve()), function.__module__, name, inspect.getsource(function)
        )

    @property
    def folder(self) -> str:
        """The folder its module is imported from."""
        depth = self.module.count(".")
        return str(Path(self.file).parents[depth])

    def load(self) -> Callable:
        """The function, from its script or its module.

        Returns
        -------
        Callable
            The function `case(site, call)`.
        """
        if self.module == "__main__":
            return runpy.run_path(self.file, run_name="__campaign__")[self.name]
        return getattr(importlib.import_module(self.module), self.name)


@dataclass(frozen=True)
class Case:
    """What is played on every site: the tables of a project, or a function.

    Parameters
    ----------
    label : str | None
        Name of the case, None when it is the only one, so the run is named after the site.
    project : Document | None, optional
        Tables of a project, None for a function case.
    function : CaseFunction | None, optional
        Case function, None for a project case.
    """

    label: str | None  # None when it is the only case: the run is named after the site
    project: Document | None = None
    function: CaseFunction | None = None


@dataclass(frozen=True)
class Job:
    """One case on one site, which a process takes whole.

    Parameters
    ----------
    name : str
        Name of the run, `<site>` or `<site>-<case>`.
    label : str | None
        Name of the case, None when it is the only one.
    row : dict[str, Any]
        Row of the sites table.
    values : dict[str, Any]
        Dotted keys the row sets, plus `run.name` and `site.name`.
    case : Case
        Case to play.
    digest : str
        Digest of what the case depends on, from `campaign.case.digest_of`.
    record : Path
        File of the record, `.hmp/campaign/<campaign>/<name>.json`.
    root : Path
        Project folder of the call.
    data_root : Path
        Folder of the input data.
    bounds : Bounds, optional
        Bounds of the call.
    lock : Path | None, optional
        Lockfile a frozen campaign reads its data from.
    """

    name: str  # of the run: <site> or <site>-<case>
    label: str | None
    row: dict[str, Any]  # of the sites table
    values: dict[str, Any]  # dotted keys the row sets, plus run.name and site.name
    case: Case
    digest: str
    record: Path
    root: Path
    data_root: Path
    bounds: Bounds = field(default_factory=Bounds)
    lock: Path | None = None  # the lockfile a frozen campaign reads its data from


def plain(row: Mapping[str, Any]) -> dict[str, Any]:
    """A row of the sites table as JSON values, a geometry as WKB.

    Parameters
    ----------
    row : Mapping[str, Any]
        Row of the sites table, or values it sets. Set in `campaign.run._jobs_of`.

    Returns
    -------
    dict[str, Any]
        The same keys with values JSON can hold.
    """
    from shapely import to_wkb

    return {
        str(key): to_wkb(value, hex=True)
        if hasattr(value, "geom_type")
        else str(value)
        if isinstance(value, Path)
        else value
        for key, value in row.items()
    }


def stamps_of(options: Any, root: Path) -> list[list]:
    """The files the options name, by path, size and date: a changed file is another digest.

    Parameters
    ----------
    options : Any
        Options of a project, or a list of paths, that name files. From `config.load.project_of` or
        set in `campaign.run._files_of`.
    root : Path
        Folder the file names are read from.

    Returns
    -------
    list[list]
        [path, size in bytes, modification time in ns] of each file.
    """
    rows = []
    for path in files_named(options, root):
        stat = path.stat()
        rows.append([path.as_posix(), stat.st_size, stat.st_mtime_ns])
    return rows


def digest_of(case: Case, stamps: list, row: Mapping[str, Any], values: Mapping[str, Any]) -> str:
    """The digest of what a case on a site depends on, `stamps` being the files its project names.

    A covariate of the table changes nothing for a project. A function may read the whole row.

    Parameters
    ----------
    case : Case
        Case to play. Set in `campaign.run._jobs_of`.
    stamps : list
        Stamps of the files the case reads, from `campaign.case.stamps_of`.
    row : Mapping[str, Any]
        Row of the sites table, part of the digest for a function case only. Set in
        `campaign.run._jobs_of`.
    values : Mapping[str, Any]
        Dotted keys the row sets, plus `run.name` and `site.name`. Set in `campaign.run._jobs_of`.

    Returns
    -------
    str
        SHA-256 digest.
    """
    project = None
    if case.project is not None:
        project = dict(case.project.values)
        run = project.get("run", {})
        if run.get("mode") == "simulation":  # written or not, the case is the same
            project["run"] = {k: v for k, v in run.items() if k != "mode"}
    return sha256_value(
        {
            "sources": source_digest(),
            "project": project,
            "function": case.function.source if case.function is not None else None,
            "row": plain(row) if case.function is not None else None,
            "values": plain(values),
            "files": stamps,
        }
    )


# -- playing it ----------------------------------------------------------------------------------


def project_of_job(job: Job) -> ProjectBase:
    """The project of a job: the one of its case, with the values of its site laid over it.

    Parameters
    ----------
    job : Job
        Job of a project, from `campaign.run._jobs_of`.

    Returns
    -------
    ProjectBase
        Project of the run.
    """
    return project_of(laid_over(job.case.project, set=job.values))


def _run_of(
    job: Job, call: Call, undelivered: list[Exception]
) -> tuple[Run | None, FiguresOptions]:
    """Play the project of a job, or call its function. Give the figures that are left to draw.

    Parameters
    ----------
    job : Job
        Job to play, from `campaign.run._jobs_of`.
    call : Call
        Call of the case. Set in `campaign.case.play`.
    undelivered : list[Exception]
        List the run fills with errors to raise once the figures are drawn. Set in
        `campaign.case.play`.

    Returns
    -------
    run : Run | None
        Run of the case, None when the function returns None.
    figures : FiguresOptions
        Figures that are left to draw.

    Raises
    ------
    ConfigError
        When the case function returns something else than a Run, a Project or None.
    """
    from hydromodpy.pipeline.run import run

    if job.case.function is None:
        project = project_of_job(job)
        while True:
            try:
                done = run(project, call, draw=False, undelivered=undelivered)
                return done, project.figures
            except PipelineError as error:
                if error.code != "E507":
                    raise
            # another case computes the same solution now: its run is the one of this case too
            check_stop(call)
            time.sleep(TWIN_S)
    import pandas as pd

    out = job.case.function.load()(pd.Series(job.row), call)
    if isinstance(out, ProjectBase):
        return run(out, call, draw=False, undelivered=undelivered), out.figures
    if out is None or isinstance(out, Run):
        return out, FiguresOptions()
    raise ConfigError(
        f"the case function returned a {type(out).__name__}, return a Run, a Project or None",
        code="E101",
    )


def _scores_of(run: Run) -> dict[str, float]:
    """`<variable>_<metric>` -> value, after the station when there are several.

    A score on the check period of a calibration ends in `_check`.

    Parameters
    ----------
    run : Run
        Run of the case. From `campaign.case._run_of`.

    Returns
    -------
    dict[str, float]
        Value of each score by its key.
    """
    if "metrics" not in run.tables():
        return {}
    frame = run.table("metrics")
    several = frame["station_id"].nunique() > 1
    return {
        "_".join(
            [
                *([row.station_id] if several else []),
                row.variable,
                row.metric,
                *(["check"] if row.window_role == "check" else []),
            ]
        ): float(row.value)
        for row in frame.itertuples()
    }


def window_scores(run: Run, windows: Sequence[WindowOptions]) -> dict[str, float]:
    """`<variable>_<metric>_<window>` -> the score of a run against its records on each window.

    The station comes first when the run has several. A cell stays empty when a record has no
    value in the window. A window with no day in the run is refused.

    Parameters
    ----------
    run : Run
        Sealed run to score. From `runs.run.open`.
    windows : Sequence[WindowOptions]
        Windows of days, from `[[sites.windows]]`.

    Returns
    -------
    dict[str, float]
        Score by key, empty when the run has no records.

    Raises
    ------
    ConfigError
        When the run has no dates, or a window has no day in it.
    """
    outputs = outputs_of_run(run)
    if outputs.ends is None:
        raise ConfigError(
            f"[[sites.windows]] score days and the run {run.name} has no dates, give [run] start "
            "and end",
            code="E101",
        )
    for window in windows:
        period = (window.start, window.end)
        if not any(
            steps_in(outputs.starts, outputs.ends, how, period, window.months).any()
            for how in ("mean", "point")
        ):
            raise ConfigError(
                f"the window {window.name} has no day in the run {run.name}, which goes from "
                f"{outputs.starts[0]} to {outputs.ends[-1]}: change its start, end or months",
                code="E101",
            )
    if "records" not in run.tables():
        return {}
    records = run.table("records")
    records = records[records["variable"].isin(OBSERVED)].drop_duplicates(
        ["variable", "station_id"]
    )
    several = records["station_id"].nunique() > 1
    gauges = int((records["variable"] == "discharge").sum())
    out = {}
    for row in records.itertuples():
        variable = OBSERVED[row.variable]
        # as a calibration does: several gauges are each read in the cells that drain to them
        at = (row.x, row.y) if variable == "discharge" and gauges > 1 else None
        for window in windows:
            for metric in window.metrics:
                if variable not in METRICS[metric].series:
                    continue
                parts = [*([row.station_id] if several else []), variable, metric, window.name]
                try:
                    out["_".join(parts)] = run.score(
                        variable,
                        metric,
                        row.station_id,
                        period=(window.start, window.end),
                        months=window.months,
                        at=at,
                    )
                except (ResultsError, NotFoundError) as error:
                    warn(f"{run.name}, window {window.name}: {error.message}")
    return out


def _parameters_of(run: Run) -> dict[str, float]:
    """`model.<name>` -> value, so the result table is the sites table of the next campaign.

    A parameter with several zones has no such key, it gives `<name>_<zone>` columns.

    Parameters
    ----------
    run : Run
        Run of the case. From `campaign.case._run_of`.

    Returns
    -------
    dict[str, float]
        Parameter values by column name.
    """
    if "parameters" not in run.tables():
        return {}
    out = {}
    for name, part in run.table("parameters").groupby("param_name"):
        if len(part) == 1 and field_at(project_class(), ("model", name)) is not None:
            out[f"model.{name}"] = float(part["value"].iloc[0])
        else:
            out |= {
                f"{name}_{zone}": float(value)
                for zone, value in zip(part["zone_id"], part["value"], strict=True)
            }
    return out


def _peak_of(run: Run) -> float | None:
    """The largest memory the process of the run took, in MB.

    Parameters
    ----------
    run : Run
        Run of the case. From `campaign.case._run_of`.

    Returns
    -------
    float | None
        The `max_rss_mb` of its profile, None for a run without a profile.
    """
    try:
        return run.profile().attrs.get("max_rss_mb")
    except NotFoundError:  # a run made by a function without a clock
        return None


def _found_in(run: Run) -> dict[str, Any]:
    """What the result table takes from a completed run.

    Parameters
    ----------
    run : Run
        Completed run. From `campaign.case._run_of`.

    Returns
    -------
    dict[str, Any]
        Name, label, peak memory, scores, parameters, and the catchment as WKB with its area and
        CRS.
    """
    from shapely import to_wkb

    out: dict[str, Any] = {
        "run": run.name,
        "label": run.label().name,
        "peak_mb": _peak_of(run),
        "scores": _scores_of(run),
        "parameters": _parameters_of(run),
    }
    if "catchment" in run.tables():
        catchment = run.table("catchment")
        shape = catchment.geometry.union_all()
        crs = str(catchment.crs) if catchment.crs is not None else None
        out |= {"catchment": to_wkb(shape, hex=True), "area": float(shape.area), "crs": crs}
    return out


def play(job: Job) -> dict:
    """Play a job, write its record and return it. An error is a record, not an exception.

    Parameters
    ----------
    job : Job
        Job to play, from `campaign.run._jobs_of`.

    Returns
    -------
    dict
        Record of the case, with its status, error and time in s.
    """
    started = time.monotonic()
    job.record.unlink(missing_ok=True)  # a task killed now leaves no answer of a former one
    call = Call(job.root, job.data_root, bounds=job.bounds, lock=job.lock, clock=Clock())
    # its standard error is a file that the campaign reads, or the output of a Slurm task
    call = replace(call, listeners=(Lines(to_stream, read=True),))
    record = {"schema": RECORD_SCHEMA, "digest": job.digest, "run": job.name, "error": None}
    try:
        undelivered: list[Exception] = []
        run, figures = _run_of(job, call, undelivered)
        if run is None:
            record["status"] = "skipped"
        else:
            record |= {"status": run.status, **_found_in(run)}
            try:
                with logged(call, log_of(run.path)) as heard:
                    draw_run(figures, run, heard)
            except DisplayError as error:  # the case is complete, the campaign says it at its end
                record["error"] = f"DisplayError: {error}"
            if undelivered:  # raised once the figures are drawn: the case failed
                raise undelivered[0]
    except (Exception, KeyboardInterrupt) as error:  # `hmp stop` of one case is an interrupt
        message = " ".join(str(error).split())
        status = "stopped" if isinstance(error, KeyboardInterrupt) else "failed"
        record |= {"status": status, "error": f"{type(error).__name__}: {message}"}
    record["seconds"] = round(time.monotonic() - started, 3)
    job.record.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(job.record, json.dumps(record, indent=1) + "\n")
    return record


def record_of(job: Job) -> dict | None:
    """The last record of a job, None when it never ended.

    Parameters
    ----------
    job : Job
        Job whose record is read, from `campaign.run._jobs_of`.

    Returns
    -------
    dict | None
        Record of the job, or None.
    """
    if not job.record.is_file():
        return None
    record = json.loads(job.record.read_text(encoding="utf-8"))
    return record if record.get("schema") == RECORD_SCHEMA else None


def main() -> None:
    """Play the job written on the standard input: the process of a case."""
    # the job is made by the parent process, on this machine: it is no foreign pickle
    with terminate_as_interrupt():
        play(pickle.load(sys.stdin.buffer))
