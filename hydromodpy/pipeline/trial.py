"""One trial of a calibration on one catchment: values in, score out, nothing written.

    values -> project -> Model -> flow -> score

The values are laid over the project like `--set`, so a trial is the run the project gives with these
values, and its score is the one `run.score` finds in that run, to the digits the run keeps. What a
trial does not touch is made once by `prepare_case`: the site, the data, the mesh, the targets put on
the cells and the steps. The flow starts from the simulation of the trial before when only properties
moved (`rerun` of the solver), and only the fields the targets need are read.

A process keeps the flow of its best trials. `record_trial` makes an ordinary run of one of them,
through the same code as `run`, so the answer of a calibration is not solved a second time.
"""

from __future__ import annotations

import dataclasses
import math
import pickle
import shutil
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from hydromodpy.calibration.journal import Mark, mark_of
from hydromodpy.calibration.method import Score
from hydromodpy.calibration.options import CalibrationOptions, MemoryNumbers, PhaseOptions
from hydromodpy.calibration.targets import (
    Ready,
    Scene,
    TargetOptions,
    check_the_exits,
    check_the_floor,
    conductivities,
    is_signed,
    prepare,
    score,
    score_rows,
)
from hydromodpy.call import Call, Clock
from hydromodpy.config.explain import unit_of_text
from hydromodpy.config.load import document_at, keys_of, laid_over, project_of
from hydromodpy.config.quantities import TOUCHED, refuse_another_way
from hydromodpy.config.schema import Document, ProjectBase, project_class
from hydromodpy.errors import CalibrationError, ConfigError, SolverError
from hydromodpy.events import Warnings, doing
from hydromodpy.io import sha256_file, sha256_value
from hydromodpy.model import Model, changed
from hydromodpy.model.properties import KINDS, PROPERTY_IDS, properties_of, zone_values
from hydromodpy.options import Options, class_of, field_at
from hydromodpy.pipeline.data import data_of
from hydromodpy.pipeline.prepare import (
    Prepared,
    model_of,
    model_site_of,
    model_step,
    prepare_inputs,
    prepare_model,
    solver_of,
)
from hydromodpy.pipeline.record import catchment_rows
from hydromodpy.pipeline.run import Identity, record_solved
from hydromodpy.runs.identity import files_named
from hydromodpy.runs.run import Run
from hydromodpy.runs.score import outputs_of_store
from hydromodpy.scoring import source_of_metric
from hydromodpy.solvers import Sim, read, solve
from hydromodpy.store import MemoryStore
from hydromodpy.time import starts
from hydromodpy.units import to_si

# -- the project of a trial -----------------------------------------------------------------------


def phase_document(
    project: ProjectBase, phase: PhaseOptions, fixed: Mapping[str, float]
) -> Document:
    """The project of a phase: the regime and the keys it changes, and the values found before.

    A trial is a simulation solved in one piece, so [calibration], [run] chunk and until go.

    Parameters
    ----------
    project : ProjectBase
        Project of the case.
    phase : PhaseOptions
        Options of the phase, from `[calibration]`.
    fixed : Mapping[str, float]
        SI values by key found before this phase.

    Returns
    -------
    Document
        Project of the phase, a simulation without `[calibration]`, `[sites]` and `[run] chunk`.
    """
    document = project.document
    if document is None:
        from hydromodpy.config.write import tables_of

        document = Document(project.root, tables_of(project), {})
    values = {k: v for k, v in document.values.items() if k not in ("calibration", "sites")}
    if "run" in values:
        values["run"] = {k: v for k, v in values["run"].items() if k not in ("chunk", "until")}
    changes = {"run.mode": "simulation"} | dict(phase.set)
    if phase.regime is not None:
        changes["run.regime"] = phase.regime
    laid = laid_over(Document(document.root, values, document.origins), set=changes)
    return with_values(laid, fixed)


def with_values(document: Document, values: Mapping[str, float]) -> Document:
    """The project with SI values by key laid over it.

    Parameters
    ----------
    document : Document
        Tables of the project.
    values : Mapping[str, float]
        SI value of each key to write.

    Returns
    -------
    Document
        Project with these values.
    """
    return laid_over(document, set={k: written_value(document, k, v) for k, v in values.items()})


def written_value(document: Document, key: str, value: float) -> float | str:
    """An SI value as the project writes it at a key: in the unit of its table, or with its own.

    Parameters
    ----------
    document : Document
        Tables of the project.
    key : str
        Dotted key of the project. Set in `pipeline.calibrate._Play._write_found` or
        `pipeline.trial.with_values`.
    value : float
        Value in SI. Set in `pipeline.calibrate._Play._write_found` or `pipeline.trial.with_values`.

    Returns
    -------
    float | str
        The value in the unit of its table, or a text with the unit written at the key, else
        unchanged.
    """
    beside, inside = _units_at(document, key)
    if beside:
        return value / float(to_si(1.0, beside))
    if inside:
        return f"{float(value / to_si(1.0, inside))!r} {inside}"
    kept = _kept_unit(document, key)
    if kept:  # nothing or a bare 0 is written there, and a soil depth is refused without its unit
        return f"{float(value / to_si(1.0, kept))!r} {kept}"
    return value


def _kept_unit(document: Document | None, key: str) -> str | None:
    """The unit the options class keeps a quantity in, when it is not the SI one.

    A soil depth is kept in mm and a duration of the soil in days, so the number read back from the
    options is not in SI.

    Parameters
    ----------
    document : Document | None
        Tables of the project, None for a project made without a file.
    key : str
        Dotted key of one number of the project.

    Returns
    -------
    str | None
        Unit of the number, None when it is in SI or has no unit.
    """
    values = None if document is None else document.values
    found = field_at(project_class(), keys_of(key), values)
    short = None if found is None else class_of(found.annotation, None)
    if short is not None and short.shorthand is not None:  # `capacity = "150 mm"` is its value
        found = short.model_fields[short.shorthand]
    unit = "" if found is None else unit_of_text(found)
    return unit if unit and to_si(1.0, unit) != 1.0 else None


def _units_at(document: Document, key: str) -> tuple[str | None, str | None]:
    """The unit the table of a number carries for it, and the one written in the text of the number.

    The zones of a property and the seasons of a rate share the unit of their table. A rate is
    refused without a unit, so a number put in place of "0.8 mm/day" takes the same one.

    Parameters
    ----------
    document : Document
        Tables of the project.
    key : str
        Dotted key of the project.

    Returns
    -------
    beside : str | None
        Unit that the table of the number carries, None without one.
    inside : str | None
        Unit written in the text of the number, None without one or when the table carries one.
    """
    keys = keys_of(key)
    if keys[0] != "model":
        return None, None
    up = 2 if keys[-2] in ("values", "by_season") else int(keys[-1] == "value")
    table = document_at(document, keys[: len(keys) - up])
    if isinstance(table, Mapping):
        if table.get("unit") and (up == 2 or "value" in table):
            return table["unit"], None
        table = table.get("value")
    if isinstance(table, str) and up < 2 and keys[1] not in PROPERTY_IDS:
        return None, _number(table)[1] or None
    return None, None


def si_at(project: ProjectBase, key: str) -> float:
    """The SI value a project has at a key.

    Parameters
    ----------
    project : ProjectBase
        Project that holds the value. From `config.load.project_of`.
    key : str
        Dotted key of one number of the project.

    Returns
    -------
    float
        Value in SI.

    Raises
    ------
    ConfigError
        When the key holds no single number.
    """
    keys = keys_of(key)
    if keys[0] == "model" and keys[1:] and keys[1] in PROPERTY_IDS:
        field_ = properties_of(project.model, transient=True).get(keys[1])
        if field_ is not None and keys[2:] in ((), ("value",)) and field_.value is not None:
            return float(to_si(*_number(field_.value), KINDS[keys[1]]))
        if field_ is not None and keys[2:3] == ("values",) and len(keys) == 4:
            return zone_values(keys[1], field_)[keys[3]]
    at: Any = project
    for name in keys:
        at = at.get(name) if isinstance(at, Mapping) else getattr(at, name, None)
    if isinstance(at, Options):  # `thickness = "30 m"` is its value, and so is a constant rate
        at = getattr(at, at.shorthand or "value", at)
    if isinstance(at, str) and not _is_word(at):  # a rate keeps the unit it was written with
        return float(to_si(*_number(at)))
    if isinstance(at, bool) or not isinstance(at, int | float):
        raise ConfigError(
            f"{key} holds {'nothing' if at is None else 'a table or a text'}, a calibration needs "
            "the key of one number",
            code="E101",
        )
    beside = None if project.document is None else _units_at(project.document, key)[0]
    return float(to_si(float(at), beside or _kept_unit(project.document, key)))


def _number(value: float | str) -> tuple[float, str]:
    """Split a number from its unit.

    Parameters
    ----------
    value : float | str
        Number, or text with a unit.

    Returns
    -------
    number : float
        The number.
    unit : str
        Its unit, empty without one.
    """
    from hydromodpy.units import parse

    return parse(value) if isinstance(value, str) else (float(value), "")


def bounds_in_si(
    document: Document, key: str, bounds: tuple[float | str, float | str]
) -> tuple[float, float]:
    """The bounds of a parameter in SI, each one tried in the project so a wrong one is refused.

    A bound is what the project would write at this key. A bare number is then in the unit of its
    table, when the table has one, and in SI elsewhere.

    Parameters
    ----------
    document : Document
        Tables of the project.
    key : str
        Dotted key the parameter writes.
    bounds : tuple[float | str, float | str]
        Low and high bound as the project would write them at this key, a bare number in the unit of
        its table when it has one, else in SI.

    Returns
    -------
    low : float
        Low bound in SI.
    high : float
        High bound in SI.

    Raises
    ------
    ConfigError
        When the key is in a section a parameter cannot write, or when one value there would
        replace a map, zones or a record.
    """
    if keys_of(key)[0] not in TOUCHED:
        raise ConfigError(
            f"a parameter cannot write {key}: it takes a key of {', '.join(TOUCHED)}, the others "
            "change the cells or the steps the targets are compared on",
            code="E101",
        )
    refuse_another_way(project_of(document), key)
    beside, _ = _units_at(document, key)
    if beside:  # the table refuses a text with a unit of its own
        bounds = tuple(
            float(to_si(*_number(v))) / float(to_si(1.0, beside)) if isinstance(v, str) else v
            for v in bounds
        )
    low, high = (si_at(project_of(laid_over(document, set={key: v})), key) for v in bounds)
    return low, high


# -- a catchment ready for its trials -------------------------------------------------------------


@dataclass(frozen=True)
class CasePhase:
    """One phase on one catchment, ready for its trials. Written on disk, read by the processes.

    Parameters
    ----------
    document : Document
        Tables of the project of the phase, without the values of the trials, from
        `pipeline.trial.phase_document`.
    keys : dict[str, str]
        Key of the project that each parameter writes.
    prepared : Prepared
        Project prepared up to its Model, from `pipeline.prepare.prepare_model`.
    ready : Ready
        Targets put on the cells and the steps, from `calibration.targets.prepare`.
    key : str
        Digest of what a score depends on, but for the values of the trial.
    max_budget_error : float
        Largest water budget error accepted, in %.
    """

    document: Document  # of the phase, without the values of the trials
    keys: dict[str, str]  # parameter -> the key of the project it writes
    prepared: Prepared
    ready: Ready
    key: str  # digest of what a score depends on, but for the values of the trial
    max_budget_error: float  # %


@dataclass
class Bench:
    """What a process keeps from one trial to the next.

    Parameters
    ----------
    folder : Path
        Folder where the solvers of the process write.
    memory : MemoryNumbers
        Numbers of cases and inputs kept in memory.
    inputs : dict[str, Prepared], optional
        Site and data already prepared, by digest.
    cases : dict[Path, CasePhase], optional
        Cases already read, by place.
    last : dict[Path, Sim], optional
        Flow the next trial of each case starts from, by place.
    kept : dict[tuple, Sim], optional
        Flows worth a run, by (place, mark).
    """

    folder: Path  # where its solvers write
    memory: MemoryNumbers = MemoryNumbers()
    inputs: dict[str, Prepared] = field(default_factory=dict)  # site and data, by digest
    cases: dict[Path, CasePhase] = field(default_factory=dict)
    last: dict[Path, Sim] = field(default_factory=dict)  # the flow the next trial starts from
    kept: dict[tuple, Sim] = field(default_factory=dict)  # (place, mark) -> a flow worth a run


def open_bench(folder: Path, memory: MemoryNumbers = MemoryNumbers()) -> Bench:
    """The bench of a process of `workers.py`.

    Parameters
    ----------
    folder : Path
        Folder where the solvers of the process write.
    memory : MemoryNumbers, optional
        Numbers of cases and inputs kept in memory.

    Returns
    -------
    Bench
        Empty bench.
    """
    return Bench(folder, memory)


def _newest(held: dict, key: Any, value: Any, size: int) -> None:
    """Put a value last in a dict that holds `size` of them.

    Parameters
    ----------
    held : dict
        Dict that keeps the newest values. From `Bench.cases` or `Bench.inputs`.
    key : Any
        Key of the value.
    value : Any
        Value put last.
    size : int
        Number of values kept. From `MemoryNumbers.cases_held` or `MemoryNumbers.inputs_held`.
    """
    held.pop(key, None)
    held[key] = value
    while len(held) > size:
        del held[next(iter(held))]


@dataclass(frozen=True)
class Brief:
    """What the session needs to know of a case that is ready.

    Parameters
    ----------
    key : str
        Digest of what a score depends on, but for the values of the trial.
    signed : bool
        True when the targets give a misfit that has a sign.
    solves : bool
        True when a trial needs a solve.
    sizes : dict[str, int]
        Number of observations of each target.
    observed : dict[str, pd.DataFrame]
        Table of each target, one row per observation.
    compared : dict[str, dict]
        Metric, share in the cost and accuracy of each target.
    sources : list[dict]
        What reads each file, and its checksum.
    doubts : list[str]
        What is wrong with the measurements, in words.
    windows : list[tuple[str, str]]
        First and last days compared.
    cells : int
        Number of cells of the grid.
    warnings : list[str]
        What the site, the data and the model said.
    """

    key: str
    signed: bool
    solves: bool
    sizes: dict[str, int]  # observations of each target
    observed: dict[str, pd.DataFrame]  # of each target, one row per observation
    compared: dict[str, dict]  # of each target: its metric, its share in the cost, its accuracy
    sources: list[dict]  # what reads each file, and its checksum
    doubts: list[str]  # what is wrong with the measurements, in words
    windows: list[tuple[str, str]]  # the days compared, first and last
    cells: int
    warnings: list[str]  # what the site, the data and the model said


def prepare_case(
    bench: Bench,
    place: Path,
    document: Document,
    keys: Mapping[str, str],
    options: CalibrationOptions,
    phase: PhaseOptions,
    call: Call,
) -> Brief:
    """Make once what the trials of a phase share, write it in `place`, and say what it holds.

    Parameters
    ----------
    bench : Bench
        What the process keeps between trials, from `pipeline.trial.open_bench`.
    place : Path
        File the case is written in.
    document : Document
        Tables of the project of the phase, from `pipeline.trial.phase_document`.
    keys : Mapping[str, str]
        Key of the project that each parameter writes.
    options : CalibrationOptions
        Options of the calibration, from `[calibration]`.
    phase : PhaseOptions
        Options of the phase, from `[calibration]`.
    call : Call
        Bounds of the session.

    Returns
    -------
    Brief
        What the session needs to know of the case.
    """
    project = project_of(document)
    targets = {name: options.targets[name] for name in phase.targets}
    doubts = check_the_exits(targets, keys.values(), project.model)
    said = Warnings()
    call = dataclasses.replace(call, work=bench.folder, listeners=(said,))
    window = project.run.model_dump(mode="json", include={"start", "end"})
    estimates = project.model.recharge_estimates
    asked = [project.site, project.data, *([estimates] if estimates is not None else [])]
    digest = sha256_value([window, str(call.root), *(o.model_dump(mode="json") for o in asked)])
    if digest not in bench.inputs:
        inputs = prepare_inputs(project, call)
        _newest(bench.inputs, digest, inputs, bench.memory.inputs_held)
    prepared = prepare_model(dataclasses.replace(bench.inputs[digest], project=project, call=call))
    _check_the_floor(bench.inputs[digest], document, keys, options, phase, call)
    weights = (
        dict(phase.targets)
        if isinstance(phase.targets, dict)
        else {name: target.weight for name, target in targets.items()}
    )
    scene = Scene(
        prepared.model, prepared.site, prepared.step.loaded, options.period, options.check_period
    )
    ready = prepare(targets, weights, scene, (phase.period, phase.check_period))
    compared = [
        weights,
        phase.period or options.period,
        phase.check_period or options.check_period,
        options.max_budget_error,
        {name: target.model_dump(mode="json") for name, target in targets.items()},
        {name: source_of_metric(target.metric) for name, target in targets.items()},
    ]
    key = sha256_value([Identity.of(prepared).key(), compared, dict(keys)])
    case = CasePhase(document, dict(keys), prepared, ready, key, options.max_budget_error)
    place.parent.mkdir(parents=True, exist_ok=True)
    # a Project is of a class made at run time, which does not pickle: it is read again from its
    # tables
    slim = dataclasses.replace(
        case,
        prepared=dataclasses.replace(
            prepared, project=None, call=dataclasses.replace(call, clock=Clock(on=False), work=None)
        ),
    )
    place.write_bytes(pickle.dumps(slim, protocol=pickle.HIGHEST_PROTOCOL))
    _newest(bench.cases, place, case, bench.memory.cases_held)
    return Brief(
        key,
        ready.signed,
        ready.solves,
        {name: target.size for name, target in ready.targets.items()},
        {name: target.table() for name, target in ready.targets.items()},
        {name: _compared(ready, name) for name in ready.targets},
        _sources(prepared),
        doubts
        + [
            f"{name}: {text}"
            for name, target in ready.targets.items()
            for text in getattr(target, "doubts", ())
        ],
        _windows(targets, phase, options, prepared.model),
        int(prepared.grid.n_cells),
        list(said),
    )


def _check_the_floor(
    inputs: Prepared,
    document: Document,
    keys: Mapping[str, str],
    options: CalibrationOptions,
    phase: PhaseOptions,
    call: Call,
) -> None:
    """Build the model at the low bound of K, when a written floor could hold the conductance.

    Parameters
    ----------
    inputs : Prepared
        Prepared site and data, from `pipeline.prepare.prepare_inputs`.
    document : Document
        Tables of the project of the phase, from `pipeline.trial.phase_document`.
    keys : Mapping[str, str]
        Key of the project that each parameter writes.
    options : CalibrationOptions
        Options of the calibration, from `[calibration]`.
    phase : PhaseOptions
        Options of the phase, from `[calibration]`.
    call : Call
        Bounds of the session. Set in `pipeline.trial.prepare_case`.
    """
    drain = project_of(document).model.drain
    moved = conductivities(keys.values())
    networks = [n for n in phase.targets if options.targets[n].kind == "network"]
    if not networks or not moved or drain is None or "floor" not in drain.model_fields_set:
        return
    low = {
        key: bounds_in_si(document, key, phase.bounds.get(n) or options.parameters[n].bounds)[0]
        for n, key in keys.items()
        if key in moved
    }
    at_low = project_of(with_values(document, low))
    model = prepare_model(dataclasses.replace(inputs, project=at_low, call=call)).model
    check_the_floor(networks[0], model, drain)


def _windows(
    targets: Mapping[str, TargetOptions],
    phase: PhaseOptions,
    options: CalibrationOptions,
    model: Model,
) -> list[tuple[str, str]]:
    """The days the targets were fitted on, first and last. Without a period, the whole run.

    A map of the streams has no days, but its period says which ones the simulated network is of.

    Parameters
    ----------
    targets : Mapping[str, TargetOptions]
        Targets of the phase, by name. Set in `pipeline.trial.prepare_case`.
    phase : PhaseOptions
        Options of the phase, from `[calibration]`.
    options : CalibrationOptions
        Options of the calibration, from `[calibration]`.
    model : Model
        Model of the case, from `pipeline.prepare.prepare_model`.

    Returns
    -------
    list[tuple[str, str]]
        Sorted (first, last) days fitted on, empty when no target has days.
    """
    whole = None
    if model.time.dated:
        ends = np.array([starts(model.time)[0], model.time.ends[-1] - np.timedelta64(1, "s")])
        whole = tuple(ends.astype("datetime64[D]"))
    days = {
        phase.period or one.period or options.period or (None if one.kind == "network" else whole)
        for one in targets.values()
    }
    return sorted((str(first), str(last)) for first, last in days - {None})


def _compared(ready: Ready, name: str) -> dict:
    """How a target counts in the cost, for the width of the values found.

    Parameters
    ----------
    ready : Ready
        Targets of the case, from `calibration.targets.prepare`.
    name : str
        Name of the target. Set in `pipeline.trial.prepare_case`.

    Returns
    -------
    dict
        Time step in days, metric, share, accuracy and sign flag of the target.
    """
    target = ready.targets[name]
    # one signed number to bring to zero, a gap of a stream network or of a water balance
    signed = is_signed(target.options)
    observed = getattr(target, "observed", None)
    return {
        "step_days": observed[0].step_days if isinstance(observed, list) else None,
        "metric": target.options.metric,
        "share": ready.weights[name] / ready.scales[name],
        "accuracy": target.accuracy if signed or getattr(target, "known_accuracy", True) else None,
        "signed": signed,
    }


def _sources(prepared: Prepared) -> list[dict]:
    """The files the model and the targets read, with the section that reads each one.

    Parameters
    ----------
    prepared : Prepared
        Project of the case, from `pipeline.prepare.prepare_model`.

    Returns
    -------
    list[dict]
        One row per file read by the data, the site, the mesh and the model.
    """
    project, step = prepared.project, prepared.step
    rows = [
        {
            "use": f"[data.{kind}]",
            "source": one.source,
            "file": str(one.path or one.origin),
            "sha256": one.sha256,
        }
        for kind, loaded in step.loaded.items()
        for one in loaded.provenance
    ]
    if step.closure is not None and step.closure.origin == "gauge":
        rows += [
            row | {"use": "[data] closure"} for row in rows if row["use"] == "[data.discharge]"
        ]
    for name in ("site", "mesh", "model"):
        rows += [
            {"use": f"[{name}]", "source": "file", "file": str(file), "sha256": sha256_file(file)}
            for file in files_named(getattr(project, name), Path(prepared.call.root))
        ]
    return rows


def _case_at(bench: Bench, place: Path) -> CasePhase:
    """A case that is ready, from this process or from the disk.

    Parameters
    ----------
    bench : Bench
        What the process keeps between trials, from `pipeline.trial.open_bench`.
    place : Path
        File of the case, written by `prepare_case`.

    Returns
    -------
    CasePhase
        Case, from the memory of the process or from the disk.
    """
    case = bench.cases.get(place)
    if case is None:
        # written by `prepare_case` of this session, on this machine: it is no foreign pickle
        case = pickle.loads(place.read_bytes())
        project = project_of(case.document)
        call = dataclasses.replace(case.prepared.call, work=bench.folder)
        case = dataclasses.replace(
            case, prepared=dataclasses.replace(case.prepared, project=project, call=call)
        )
    _newest(bench.cases, place, case, bench.memory.cases_held)
    for gone in [p for p in bench.last if p not in bench.cases]:
        _forget(bench, bench.last.pop(gone))
    return case


# -- a trial --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Played:
    """The score of a trial on one catchment, and the time each step took.

    Parameters
    ----------
    score : Score
        Score of the trial on the catchment.
    clock : dict[str, list]
        [count, total_s, max_s] of each path, see `call.Clock`.
    warnings : list[str]
        What the trial warned.
    """

    score: Score
    clock: dict[str, list]  # path -> [count, total_s, max_s], see `call.Clock`
    warnings: list[str]


def play_trial(
    bench: Bench,
    place: Path,
    values: Mapping[str, float],
    worth: Collection[Mark] | None = None,
    limit_s: float | None = None,
    changes: Mapping[str, float] | None = None,
) -> Played:
    """Solve the model with these values and compare it with the targets.

    `worth` are the marks of the trials whose flow is still worth keeping: the others are dropped
    first, and the flow of this trial is kept until the next one. None keeps no flow.
    `changes` are SI values of other keys of the project, to see what a fixed parameter moves.

    Parameters
    ----------
    bench : Bench
        What the process keeps between trials, from `pipeline.trial.open_bench`.
    place : Path
        File of the case, written by `pipeline.trial.prepare_case`.
    values : Mapping[str, float]
        Value of each parameter of the trial.
    worth : Collection[Mark] | None, optional
        Marks of the trials whose flow is still worth keeping, None to keep no flow.
    limit_s : float | None, optional
        Longest time of the solve, in seconds, None to keep the bounds of the case.
    changes : Mapping[str, float] | None, optional
        SI values of other keys of the project, to see what a fixed parameter moves.

    Returns
    -------
    Played
        Score of the trial, with its times and warnings.
    """
    case = _case_at(bench, place)
    for held in [k for k in bench.kept if k[0] == place and k[1] not in (worth or ())]:
        _forget(bench, bench.kept.pop(held))
    clock, said = Clock(), Warnings()
    call = case.prepared.call
    bounds = call.bounds if limit_s is None else dataclasses.replace(call.bounds, seconds=limit_s)
    call = dataclasses.replace(call, clock=clock, bounds=bounds, listeners=(said,))
    written = {case.keys[name]: value for name, value in values.items()} | dict(changes or {})
    with doing(call, "trial"):
        prepared = _of_trial(case, written, call)
        if not case.ready.solves:
            return Played(score(case.ready, prepared.model, None), clock.totals, said)
        sim = _flow(bench, place, prepared)
        if worth is not None and not changes:
            bench.kept[place, mark_of(values)] = sim
        # not the rounded numbers of a compact run: the steps of a method may be under a rounding
        store = MemoryStore(precision="exact")
        with clock.span("score"):
            read(sim, store, case.ready.needs)
            _refuse_the_budget(store, case.max_budget_error)
            for rows in catchment_rows(store.tables, store.time, prepared.model):
                store.write_table("timeseries", rows)
            found = score(case.ready, prepared.model, outputs_of_store(store))
    return Played(found, clock.totals, said)


def _writes(section: str, written: Collection[str]) -> bool:
    """Tell whether one of the written keys is in a section.

    Parameters
    ----------
    section : str
        Name of the section.
    written : Collection[str]
        Keys that the trial writes. Set in `pipeline.trial.play_trial` or
        `pipeline.trial.record_trial`.

    Returns
    -------
    bool
        True when at least one key is in the section.
    """
    return any(keys_of(key)[0] == section for key in written)


def _of_trial(case: CasePhase, written: Mapping[str, float], call: Call) -> Prepared:
    """The project of a trial and its Model, on the cells of the case.

    Parameters
    ----------
    case : CasePhase
        Case of the catchment, from `pipeline.trial._case_at`.
    written : Mapping[str, float]
        SI value of each key that the trial writes. Set in `pipeline.trial.play_trial` or
        `pipeline.trial.record_trial`.
    call : Call
        Bounds of the trial. From `Prepared.call` or set in `pipeline.trial.play_trial`.

    Returns
    -------
    Prepared
        Project of the trial and its Model, on the cells of the case.
    """
    with call.clock.span("project"):
        project = project_of(with_values(case.document, written))
    prepared = dataclasses.replace(case.prepared, project=project, call=call)
    if _writes("data", written):
        with call.clock.span("data"):
            step = data_of(project, prepared.site, call)
        prepared = dataclasses.replace(prepared, step=step)
    if not (_writes("data", written) or _writes("model", written)):
        return prepared
    with call.clock.span("model"):
        site = model_site_of(prepared.site, prepared.ground)
        model = model_of(project, call, site, prepared.grid, prepared.step, case.prepared.model)
    return dataclasses.replace(prepared, model=model)


def _flow(bench: Bench, place: Path, prepared: Prepared) -> Sim:
    """The flow of a trial, from the one of the trial before when the solver can.

    Parameters
    ----------
    bench : Bench
        What the process keeps between trials, from `pipeline.trial.open_bench`.
    place : Path
        File of the case.
    prepared : Prepared
        Project of the trial and its Model, from `pipeline.trial._of_trial`.

    Returns
    -------
    Sim
        Flow of the trial, started from the one of the trial before when the solver can.

    Raises
    ------
    SolverError
        When the solve fails.
    """
    before = bench.last.pop(place, None)
    solver, options = solver_of(prepared.project)
    try:
        sim = solve(prepared.model, solver, options, prepared.call, previous=before)
    except SolverError as error:
        # the folder of a trial goes with it, so its path would send to a listing that is gone
        words = error.message.partition("; read the listing in")[0]
        raise SolverError(words, code=error.code) from error
    finally:
        if before is not None:
            _forget(bench, before)
    bench.last[place] = sim
    return sim


def _forget(bench: Bench, sim: Sim) -> None:
    """Delete the files of a flow that nothing holds any more.

    Parameters
    ----------
    bench : Bench
        What the process keeps between trials, from `pipeline.trial.open_bench`.
    sim : Sim
        Flow whose files may be deleted.
    """
    held = [*bench.last.values(), *bench.kept.values()]
    if sim.folder is not None and not any(one is sim for one in held):
        shutil.rmtree(Path(sim.folder).parent, ignore_errors=True)


def _refuse_the_budget(store: MemoryStore, limit: float) -> None:
    """Refuse a flow whose water budget does not close, its score would mean nothing.

    Parameters
    ----------
    store : MemoryStore
        Fields and tables read from the flow, in memory. Set in `pipeline.trial.play_trial`.
    limit : float
        Largest water budget error accepted, in %, from `CasePhase.max_budget_error`.

    Raises
    ------
    CalibrationError
        When the water budget is off by more than the limit.
    """
    checks = store.tables.get("checks")
    if checks is None:
        return
    errors = checks.loc[checks["name"].str.endswith("percent_discrepancy"), "value"].abs()
    worst = float(errors.max()) if len(errors) else 0.0
    if not math.isfinite(worst) or worst > limit:
        raise CalibrationError(
            f"the water budget is off by {worst:.3g} %, more than max_budget_error = {limit:g}",
            code="E600",
        )


# -- the run of a trial -----------------------------------------------------------------------------


def record_trial(
    bench: Bench,
    place: Path,
    values: Mapping[str, float],
    name: str,
    facts: Mapping[str, Any],
    found: Score,
    *,
    solve_again: bool = False,
) -> str | None:
    """Make a run of a trial and give its name, None when this process has not kept its flow.

    `found` is its score, the run keeps the parts in its table `metrics`. `solve_again` solves it
    when the flow is gone.

    Parameters
    ----------
    bench : Bench
        What the process keeps between trials, from `pipeline.trial.open_bench`.
    place : Path
        File of the case.
    values : Mapping[str, float]
        Value of each parameter of the trial.
    name : str
        Name of the run.
    facts : Mapping[str, Any]
        Facts that go in the seal.
    found : Score
        Score of the trial, whose parts go in the table `metrics`.
    solve_again : bool, optional
        True to solve when the flow is gone.

    Returns
    -------
    str | None
        Name of the run, None when this process has not kept the flow.

    Raises
    ------
    CalibrationError
        When the values give another model than the one of the kept flow.
    """
    flow = bench.kept.pop((place, mark_of(values)), None)
    if flow is None and not solve_again:
        return None
    case = _case_at(bench, place)
    call = dataclasses.replace(case.prepared.call, clock=Clock())
    written = {case.keys[one]: value for one, value in values.items()}
    document = laid_over(with_values(case.document, written), set={"run.name": name})
    prepared = _of_trial(case, written, call)
    prepared = model_step(dataclasses.replace(prepared, project=project_of(document)))
    if flow is not None and (moved := changed(flow.model, prepared.model)):
        raise CalibrationError(
            f"the values of the trial give another model ({', '.join(sorted(moved))}), report it "
            "with the project file",
            code="E600",
        )
    if flow is not None and bench.last.get(place) is flow:
        del bench.last[place]  # its files go with the run
    rows = score_rows(case.ready, found.parts, found.sizes)
    done: Run = record_solved(prepared, flow, facts, rows)
    return done.name


def forget_case(bench: Bench, place: Path) -> None:
    """Drop what a process holds of a case that is over.

    Parameters
    ----------
    bench : Bench
        What the process keeps between trials, from `pipeline.trial.open_bench`.
    place : Path
        File of the case that is over.
    """
    held = [bench.kept.pop(k) for k in list(bench.kept) if k[0] == place]
    held += [bench.last.pop(place)] if place in bench.last else []
    bench.cases.pop(place, None)
    for sim in held:
        _forget(bench, sim)


NEUTRAL = {"factor": 1.0, "scale": 1.0, "offset": 0.0}
"""Options of a map that change nothing at this value."""


def fixed_values(project: ProjectBase, fitted: Collection[str]) -> dict[str, Any]:
    """Every number of [model] that no parameter fits, the defaults too, with its key.

    Parameters
    ----------
    project : ProjectBase
        Project of the case.
    fitted : Collection[str]
        Keys that the parameters fit. Set in `pipeline.calibrate._Play.phases`.

    Returns
    -------
    dict[str, Any]
        Value of every other number of `[model]` by key, the defaults too, without the neutral map
        options.
    """
    out: dict[str, Any] = {}
    fitted = {key.removesuffix(".value") for key in fitted}

    def walk(at: Any, path: tuple[str, ...]) -> None:
        """Collect the fixed numbers under one place of the tables.

        Parameters
        ----------
        at : Any
            Table or value at the path. Set in `pipeline.trial.fixed_values`.
        path : tuple[str, ...]
            Keys that lead to it. Set in `pipeline.trial.fixed_values`.
        """
        if isinstance(at, Mapping):
            for name, value in at.items():
                walk(value, (*path, name))
        elif isinstance(at, int | float | str) and not isinstance(at, bool):
            key = ".".join(path).removesuffix(".value")
            neutral = NEUTRAL.get(path[-1]) == at
            if key not in fitted and not neutral and not (isinstance(at, str) and _is_word(at)):
                out[key] = at

    properties = properties_of(project.model, transient=project.run.regime != "steady")
    declared = {name: one.model_dump(mode="json") for name, one in properties.items()}
    walk({"model": project.model.model_dump(mode="json") | declared}, ())
    return out


def _is_word(text: str) -> bool:
    """Whether a text is no number with a unit.

    Parameters
    ----------
    text : str
        Text to test. Set in `pipeline.trial.fixed_values` or `pipeline.trial.si_at`.

    Returns
    -------
    bool
        True when the text is no number with a unit.
    """
    try:
        _number(text)
    except ValueError:
        return True
    return False
