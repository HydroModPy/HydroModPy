"""What a calibration compares, in words: each target with its records, and where the recharge
comes from. `hmp check` prints it, so nobody has to read the whole project file to know the data."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import Any

from hydromodpy.calibration.options import PhaseOptions
from hydromodpy.calibration.targets import KINDS
from hydromodpy.config.load import project_of
from hydromodpy.config.schema import ProjectBase
from hydromodpy.pipeline.trial import phase_document


def compared(
    targets: Mapping[str, Any], steps: Iterable[PhaseOptions], projects: Iterable[ProjectBase]
) -> dict[str, Any]:
    """What each target compares, and what gives the recharge of the trials.

    Parameters
    ----------
    targets : Mapping[str, Any]
        Options of every target by name, from `[calibration.targets]`.
    steps : Iterable[PhaseOptions]
        Phases to play. A phase may change a data source with its `set`.
    projects : Iterable[ProjectBase]
        Project of each site.

    Returns
    -------
    dict[str, Any]
        `targets`, one sentence by name, and `recharge`, one sentence.
    """
    sites = list(projects)
    played = [(phase, _as_played(project, phase)) for phase in steps for project in sites]
    said = {}
    for name in dict.fromkeys(one for phase, _ in played for one in phase.targets):
        options = targets[name]
        observed = _each(
            _observed(project, options.observed)
            for phase, project in played
            if name in phase.targets
        )
        said[name] = KINDS[options.kind].says(options, observed)
    return {"targets": said, "recharge": _each(_recharge(project) for _, project in played)}


def _each(words: Iterable[str]) -> str:
    """The different words of several phases and sites, each once.

    Parameters
    ----------
    words : Iterable[str]
        Words of each phase and site. Set in `pipeline.compared.compared`.

    Returns
    -------
    str
        The words, joined by "or".
    """
    return " or ".join(dict.fromkeys(words))


def _as_played(project: ProjectBase, phase: PhaseOptions) -> ProjectBase:
    """The project with the keys a phase changes.

    Parameters
    ----------
    project : ProjectBase
        Project of a site. Set in `pipeline.compared.compared`.
    phase : PhaseOptions
        Phase to play. Set in `pipeline.compared.compared`.

    Returns
    -------
    ProjectBase
        The same project when the phase changes no key.
    """
    return project_of(phase_document(project, phase, {})) if phase.set else project


def _observed(project: ProjectBase, observed: Any) -> str:
    """The record a target reads, with its sources.

    Parameters
    ----------
    project : ProjectBase
        Project of a site. Set in `pipeline.compared.compared`.
    observed : Any
        The `observed` of the target: a record of `[data]`, or values.

    Returns
    -------
    str
        `data.discharge (hubeau)`, or that the values are written in the file.
    """
    if not isinstance(observed, str):
        return "the values written in the target"
    return f"{observed} ({_sources(project, observed.split('.')[1])})"


def _recharge(project: ProjectBase) -> str:
    """Where the recharge and the runoff of the model come from.

    Parameters
    ----------
    project : ProjectBase
        Project of a site. Set in `pipeline.compared.compared`.

    Returns
    -------
    str
        The table that gives them, with the sources it reads.
    """
    model = project.model
    if model.soil is not None:
        kinds = ["precipitation", "pet"] + ["temperature"] * (model.soil.snow is not None)
        read_there = [f"data.{kind} ({_sources(project, kind)})" for kind in kinds]
        return f"computed by model.soil from {' and '.join(read_there)}"
    written = model.recharge is not None and model.recharge.has_series
    loaded = ["recharge"] * (not written and project.data.recharge is not None)
    loaded += ["runoff"] * (project.data.runoff is not None)
    said = ["written in model.recharge"] * written
    return " and ".join(said + [f"data.{k} ({_sources(project, k)})" for k in loaded]) or "none"


def _sources(project: ProjectBase, kind: str) -> str:
    """The sources of one kind of data: a name such as sim2, or the name of a file.

    Parameters
    ----------
    project : ProjectBase
        Project of a site. Set in `pipeline.compared.compared`.
    kind : str
        Kind of `[data]`.

    Returns
    -------
    str
        Sources, or the formula that computes the data.
    """
    section = getattr(project.data, kind, None)
    if section is None:
        return f"missing, write [data.{kind}]"
    if formula := getattr(section, "formula", None):
        return f"formula {formula}"
    names = [Path(one.path).name if one.source == "file" else one.source for one in section.sources]
    return ", ".join(names) or f"missing, write [data.{kind}]"
