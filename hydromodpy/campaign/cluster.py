"""A campaign on a cluster: a Slurm array of one task per case, the table collected after.

    text = campaign.cluster.script(project, time="02:00:00", partition="fast", memory="8 GB")

Two tasks never write the same file, since each case has its own run folder and its own record.
So nothing coordinates them, and an array that failed is submitted again as it is: a case that is
done is given back without solving.
"""

from __future__ import annotations

import shlex
from collections.abc import Sequence
from pathlib import Path

from hydromodpy.call import Call
from hydromodpy.config.schema import ProjectBase
from hydromodpy.errors import UsageError
from hydromodpy.io import atomic_write_text
from hydromodpy.runs.export import check_destinations, targets_of

from .case import play, record_of
from .run import campaign_of, scored, written


def script(
    project: ProjectBase,
    *,
    file: str = "project.toml",
    time: str = "01:00:00",
    partition: str | None = None,
    cpus: int = 1,
    memory: str = "4 GB",
    data_root: Path | None = None,
    overlay: Sequence[str] = (),
    set: Sequence[str] = (),  # noqa: A002
) -> str:
    """Write `campaign.slurm` beside the project file `file`, and give its text.

    `overlay` and `set` are the ones `project` was read with, so each task reads the same project,
    and `data_root` is the data cache of the tasks when it is not the folder of the project.

    Parameters
    ----------
    project : ProjectBase
        Project with [sites], from `config.load.load`.
    file : str, optional
        Name of the project file the tasks read.
    time : str, optional
        Time limit of a task, as Slurm reads it.
    partition : str | None, optional
        Slurm partition, None for the default one.
    cpus : int, optional
        CPUs of each task.
    memory : str, optional
        Memory of each task, such as "8 GB".
    data_root : Path | None, optional
        Data cache of the tasks, None when it is the folder of the project. Set in
        `api.verbs.campaign`.
    overlay : Sequence[str], optional
        Overlay files the project was read with.
    set : Sequence[str], optional
        `--set` assignments the project was read with.

    Returns
    -------
    str
        Text of `campaign.slurm`.
    """
    campaign = campaign_of(project, Call.local(project.root))
    asked = {
        "job-name": campaign.name,
        "array": f"0-{len(campaign.jobs) - 1}",
        "time": time,
        "partition": partition,
        "cpus-per-task": cpus,
        "mem": memory.replace(" ", ""),  # Slurm reads 8GB, not 8 GB
    }
    laid = [f"--data-root {shlex.quote(str(data_root))}"] if data_root is not None else []
    laid += [f"--overlay {shlex.quote(str(Path(path).resolve()))}" for path in overlay]
    laid += [f"--set {shlex.quote(text)}" for text in set]
    command = " ".join(["hmp campaign", shlex.quote(file), *laid])
    lines = [
        "#!/bin/bash",
        *(f"#SBATCH --{key}={value}" for key, value in asked.items() if value is not None),
        "",
        f'{command} --case "$SLURM_ARRAY_TASK_ID"',
        "",
    ]
    text = "\n".join(lines)
    atomic_write_text(project.root / "campaign.slurm", text)
    return text


def one(project: ProjectBase, index: int, call: Call | None = None) -> dict:
    """Play the case `index` in this process and give its record: one task of the array.

    Parameters
    ----------
    project : ProjectBase
        Project with [sites]. From `api.verbs.project_of`.
    index : int
        Index of the case, from 0, the task number of the Slurm array.
    call : Call | None, optional
        Call of the run, None to let `config.schema.ProjectBase.call` build one.

    Returns
    -------
    dict
        Record of the case.

    Raises
    ------
    UsageError
        When there is no case of this index.
    """
    call = project.call(call)
    check_destinations(targets_of(project.export), call.root, call)
    campaign = campaign_of(project, call)
    last = len(campaign.jobs) - 1
    if not 0 <= index <= last:
        raise UsageError(
            f"no case {index}, the campaign {campaign.name} has the cases 0 to {last}", code="E001"
        )
    return play(campaign.jobs[index])


def collect(project: ProjectBase, call: Call | None = None):
    """The result table of what the tasks left.

    A case that did not end is `pending`, and so is one played before the project changed.

    Parameters
    ----------
    project : ProjectBase
        Project with [sites]. From `api.verbs.project_of`.
    call : Call | None, optional
        Call of the run, None to let `config.schema.ProjectBase.call` build one.

    Returns
    -------
    geopandas.GeoDataFrame
        Result table of the campaign, also written in `campaigns/`.
    """
    campaign = campaign_of(project, project.call(call))
    records = {job.name: record_of(job) for job in campaign.jobs}
    ended = {
        job.name: scored(campaign, records[job.name])
        for job in campaign.jobs
        if records[job.name] and records[job.name]["digest"] == job.digest
    }
    return written(campaign, ended)
