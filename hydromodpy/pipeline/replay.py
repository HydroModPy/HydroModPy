"""Compute a sealed run again from what its folder keeps, and say how far the two are.

The folder holds the resolved project, the arrays a script changed and the forcings a function set, and
the provenance names each input with its digest. A replay reads them, checks that the inputs are the ones
of the run, plays the project again in a new run `<name>_replay`, and compares the fields. It proves that a
run can be done again, and it brings back the fields a purge deleted.

A run whose Model a script changed in another way than by the values of its arrays is refused: the
folder says so in `replayable`.
"""

from __future__ import annotations

from pathlib import Path

import numpy as np

from hydromodpy.call import Call
from hydromodpy.config.figures import FiguresOptions
from hydromodpy.config.load import load
from hydromodpy.config.schema import ProjectBase
from hydromodpy.errors import DataError, PipelineError
from hydromodpy.io import sha256_file
from hydromodpy.pipeline.prepare import prepare
from hydromodpy.pipeline.run import play_window, run
from hydromodpy.runs.identity import edited
from hydromodpy.runs.restart import run_named
from hydromodpy.runs.run import Run, refuse_unfinished
from hydromodpy.solvers.forcing import APPLIED_FORCING
from hydromodpy.solvers.forcing import replay as recorded_forcing


def replay(first: Run, call: Call | None = None) -> tuple[Run, dict[str, float]]:
    """Play a run again. Give the new run, and the largest gap of each field with the first one."""
    refuse_unfinished(first)
    provenance = first.provenance()
    if not provenance["replayable"]["ok"]:
        raise PipelineError(
            f"{first.name} cannot be played again: {provenance['replayable']['why']}", code="E504"
        )
    project = load(first.path / "config.toml")
    call = call or Call.local(project.root)
    check_inputs(provenance["inputs"], Path(call.root))
    named = project.run.model_copy(update={"name": f"{first.name}_replay"})
    project = project.model_copy(update={"run": named, "export": [], "figures": FiguresOptions()})
    chain = provenance["chain"]
    previous = None if chain is None else before(first)
    parents = provenance["parents"]
    if previous is not None:
        _refuse_another(previous, parents[0])
        parents = parents[1:]
    project = on_the_same_parents(project, parents, Path(call.root), started=previous is not None)
    model, forcing = None, None
    if (first.path / "edits.zarr").is_dir():
        model = edited(prepare(project, call).model, first.path)
    if (first.path / APPLIED_FORCING).is_file():
        forcing = recorded_forcing(first.path / APPLIED_FORCING)
    if chain is None:
        again = run(project, call, model=model, forcing=forcing, force=True)
    else:
        again = play_window(project, call, chain["index"], model, previous)
    return again, gaps(first, again)


def on_the_same_parents(
    project: ProjectBase, parents: list[dict], root: Path, *, started: bool
) -> ProjectBase:
    """The project with each run it starts from named by its folder, so a newer version is not read.

    `started` says a window before gives the initial state, so [model.initial] run is not read.
    """
    rows = iter(parents)
    initial, zones = project.model.initial, []
    if initial.run is not None and not started:
        initial = initial.model_copy(update={"run": _place_of(next(rows), initial.run, root)})
    for zone in project.mesh.zones:
        if zone.run is not None:
            zone = zone.model_copy(update={"run": _place_of(next(rows), zone.run, root)})
        zones.append(zone)
    return project.model_copy(
        update={
            "model": project.model.model_copy(update={"initial": initial}),
            "mesh": project.mesh.model_copy(update={"zones": zones}),
        }
    )


def _place_of(row: dict, reference: str, root: Path) -> str:
    """The folder of a parent run, from the root of the project, or as the project names it."""
    place = f"runs/{row['run']}"
    if not (root / place).is_dir():
        place = reference
    _refuse_another(run_named(place, root), row)
    return place


def _refuse_another(parent: Run, row: dict) -> None:
    if sha256_file(parent.path / "manifest.json") != row["seal"]:
        raise PipelineError(
            f"the run started from {row['run']} ({row['run_id']}), and {parent.path.name} is "
            "another one now: put the first one back under runs/",
            code="E504",
        )


def before(run: Run) -> Run | None:
    """The window a window started from, None for the first of its chain."""
    index = run.provenance()["chain"]["index"]
    parts = {part.provenance()["chain"]["index"]: part for part in run.chain()}
    if index > 1 and index - 1 not in parts:
        raise PipelineError(
            f"{run.name} started from window {index - 1} of its chain, which is gone", code="E504"
        )
    return parts.get(index - 1)


def check_inputs(inputs: list[dict], root: Path) -> None:
    """Refuse a replay on other data than the ones of the run."""
    problems = []
    for row in inputs:
        if row["path"] is None:
            problems.append(f"one input is withheld from this folder, get it from {row['get']}")
            continue
        path = root / row["path"]
        if not path.is_file():
            problems.append(f"{row['path']} is gone")
        elif sha256_file(path) != row["sha256"]:
            problems.append(f"{row['path']} changed")
    if problems:
        raise DataError(
            f"the inputs of the run are not there any more: {', '.join(problems)}", code="E206"
        )


def gaps(first: Run, second: Run) -> dict[str, float]:
    """The largest absolute gap of each field both runs store, in the unit of the field."""
    a, b = first.dataset(), second.dataset()
    out = {}
    for name in a.data_vars:
        if name not in b or a[name].dtype.kind != "f" or a[name].shape != b[name].shape:
            continue
        x, y = np.asarray(a[name].values, float), np.asarray(b[name].values, float)
        gap = np.where(np.isnan(x) & np.isnan(y), 0.0, np.abs(x - y))
        # a cell computed in one run only is a gap with no size
        out[name] = float("inf") if np.isnan(gap).any() else float(gap.max(initial=0.0))
    return out
