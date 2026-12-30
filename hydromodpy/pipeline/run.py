"""Play a project: prepare it, solve it, record it, seal it.

    run(load("project.toml"))

A run is a folder of `runs/`. It is claimed first, so two processes never share one, and sealed last.
Between the two the order is: the site and the data, the solution key, the Model, the flow, then each
transport on that flow. The key says what the numbers depend on (`runs/identity.py`): when a completed
run has the same one, it is given back and nothing is solved.

A long run may be cut in windows (`[run] chunk`). Each window is a run of its own, `<name>_w1`,
`<name>_w2`..., started from the last state of the one before. The Model is built once for the whole run
and cut in time, so the windows give the numbers of the run in one piece (`model/periods.py`). A chain
that stopped goes on from its last completed window, because the ones before have the same key.
"""

from __future__ import annotations

import dataclasses
import shutil
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import ModuleType
from typing import Any

import pandas as pd

from hydromodpy.call import Call, Clock, check_stop, stop_flag_of
from hydromodpy.config.explain import moved_keys
from hydromodpy.config.schema import ProjectBase
from hydromodpy.config.write import project_text
from hydromodpy.errors import (
    ConfigError,
    HmpError,
    PipelineError,
    SolverError,
    UsageError,
)
from hydromodpy.events import count, detail, doing, logged, note, warn
from hydromodpy.io import atomic_write_text, sha256_file
from hydromodpy.model import Model, changed
from hydromodpy.model.periods import window_of, windows
from hydromodpy.model.streams import exits_said
from hydromodpy.pipeline.data import area_of
from hydromodpy.pipeline.estimates import recharge_reports
from hydromodpy.pipeline.figures import draw_run, draw_site
from hydromodpy.pipeline.ground import ground_reports
from hydromodpy.pipeline.prepare import (
    Prepared,
    prepare_inputs,
    prepare_model,
    solver_of,
    time_of,
    transports_of,
)
from hydromodpy.pipeline.record import (
    keep_solver,
    last_lines,
    record,
    record_prepared,
    write_profile,
)
from hydromodpy.platform import bin_dir, binary_name
from hydromodpy.runs.export import (
    ExportOptions,
    available,
    check_destinations,
    export,
    reaches,
    targets_of,
    variables_of,
)
from hydromodpy.runs.folder import (
    RunFolder,
    beat,
    fail,
    log_of,
    open_run,
    reopen,
    same_solution,
    seal,
    status_of,
    unfinished,
    withdraw,
    write_outcome,
)
from hydromodpy.runs.identity import (
    Edits,
    edits_between,
    files_named,
    input_rows,
    solution_key,
    write_edits,
    write_provenance,
)
from hydromodpy.runs.readme import write_readme
from hydromodpy.runs.restart import run_named, state_of
from hydromodpy.runs.run import Run, refuse_unfinished
from hydromodpy.runs.run import open as open_folder
from hydromodpy.solvers import Sim, StepView, module_of, play, read, solve
from hydromodpy.solvers.forcing import APPLIED_FORCING

TWIN_S = 1.0
"""Seconds between two looks at a run that computes the same solution."""

SOLUTION_SECTIONS = ("site", "data", "mesh", "model", "solver", "transport")
"""Sections that move a number, with the keys of `SOLUTION_RUN_KEYS` in [run]."""

SOLUTION_RUN_KEYS = frozenset(
    {"start", "end", "step", "regime", "first_period", "substeps", "outside_record"}
    | {"precision", "points", "fields", "chunk"}
)
STORAGE_KEYS = {"mantissa_bits"}  # the other keys of [run.storage] change the files, not the values


def refuse_another_mode(project: ProjectBase) -> None:
    """Refuse a project whose mode is no single run, before anything is written.

    Parameters
    ----------
    project : ProjectBase
        Project to play.

    Raises
    ------
    UsageError
        When [run] mode is `calibration` or `spinup`.
    """
    if project.mode in ("calibration", "spinup"):
        raise UsageError(
            f'[run] mode = "{project.mode}" is no single run, `hydromodpy.run` plays it',
            code="E001",
        )


@dataclass(frozen=True)
class Asked:
    """What the caller of `run` asked, the same for each window.

    Parameters
    ----------
    model : Model | None
        Model of the project changed by a script, None to take the one of the project.
    force : bool
        True to solve even when a completed run has the same solution.
    resume : bool
        True to open the last failed or stopped run of this name again, in the same folder.
    on_step : Callable[[StepView], None] | None, optional
        Function that sees each step of the flow as it ends.
    forcing : Callable | None, optional
        Function that sets the recharge, the wells or the lake runoff at the start of each step.
    solved : Sim | None, optional
        The flow, when it is solved already.
    facts : Mapping[str, Any], optional
        Facts added to the ones of the seal.
    scores : pd.DataFrame | None, optional
        Rows of the table `metrics`.
    """

    model: Model | None
    force: bool
    resume: bool
    on_step: Callable[[StepView], None] | None = None
    forcing: Callable | None = None
    solved: Sim | None = None  # the flow, when it is solved already
    facts: Mapping[str, Any] = field(default_factory=dict)  # added to the ones of the seal
    scores: pd.DataFrame | None = None  # rows of the table `metrics`


@dataclass(frozen=True)
class Window:
    """One window of a chain: its rank from 1, its stress periods, and the run it starts from.

    Parameters
    ----------
    index : int
        Rank of the window in its chain, from 1.
    count : int
        Number of windows of the chain.
    periods : slice
        Stress periods of the window, from `model.periods.windows`.
    chain : str | None, optional
        run_id of the first window, None in the first one.
    previous : Run | None, optional
        Run the window starts from.
    """

    index: int
    count: int
    periods: slice
    chain: str | None = None  # run_id of the first window, None in the first one
    previous: Run | None = None


def after_its_twin(play: Callable[[], Any], call: Call) -> Any:
    """What `play` gives, once no other run computes the same solution.

    The run that is waited for may then be the one of this project too.

    Parameters
    ----------
    play : Callable[[], Any]
        Function that makes a run.
    call : Call
        Call whose stop flag ends the wait.

    Returns
    -------
    Any
        What `play` gives.
    """
    while True:
        try:
            return play()
        except PipelineError as error:
            if error.code != "E507":
                raise
        check_stop(call)
        time.sleep(TWIN_S)


def run(
    project: ProjectBase,
    call: Call | None = None,
    *,
    model: Model | None = None,
    force: bool = False,
    resume: bool = False,
    on_step: Callable[[StepView], None] | None = None,
    forcing: Callable | None = None,
    draw: bool = True,
    show: bool = False,
    undelivered: list[Exception] | None = None,
) -> Run:
    """Play a project and give its run, under `runs/` of `call.root`.

    Parameters
    ----------
    project : ProjectBase
        Project to play.
    call : Call | None, optional
        Bounds of the run, completed by the project.
    model : Model | None, optional
        Model of the project changed by a script: what differs is kept in the run.
    force : bool, optional
        Solve even when a completed run of the project has the same solution, which is otherwise
        given back.
    resume : bool, optional
        Open the last failed or stopped run of this name again, in the same folder.
    on_step : Callable[[StepView], None] | None, optional
        Function that sees each step of the flow as it ends.
    forcing : Callable | None, optional
        Function that sets the recharge, the wells or the lake runoff at the start of each step
        (`solvers/forcing.py`). What it set is kept in the run.
    draw : bool, optional
        False leaves the figures of the project to the caller.
    show : bool, optional
        Draw the steps on the terminal as `hmp run` does. The log `logs/run.log` is always there.
    undelivered : list[Exception] | None, optional
        List that collects the failed deliveries, for a caller that still has work to do and raises
        them. None raises the first one at the end.

    Returns
    -------
    Run
        Run of the project, under `runs/` of `call.root`. A project cut in windows gives its last
        window, and `Run.chain` gives them all.
    """
    call = shared_time(project.call(call, show=show))
    refuse_another_mode(project)
    if undelivered is None:  # a campaign asked the servers once, before its first case
        check_destinations(targets_of(project.export), call.root, call)
    if project.run.last_step is not None and model is not None:
        raise ConfigError(
            '[run] mode = "prepare" stops before the solve, and a Model is given to be solved: remove '
            "one of the two",
            code="E101",
        )
    asked = Asked(model, force, resume, on_step, forcing)
    if project.run.chunk is None or project.run.last_step is not None:
        done, prepared = _play(project, call, asked, project.run.name)
    else:
        done, prepared = _play_windows(project, call, asked), None
    failed: list[Exception] = []
    # the seal is there already, and the log goes on: it is no part of it
    with logged(call, log_of(done.path)) as call:
        if project.export:
            with doing(call, "export"):
                files = []
                for k, request in enumerate(project.export):
                    count(k, len(project.export), f"{k} of {len(project.export)} exports")
                    held = [p for p in done.chain() if reaches(p, request.time, request.period)]
                    for part in held or [done]:
                        if project.run.last_step is not None:
                            request = _of_what_is_there(request, part)
                        if request is not None:
                            files += export(part, request, call, undelivered=failed)
                note(f"files: {len(files)}")
        if prepared is not None and project.run.last_step is not None:
            draw_site(project.figures, done, prepared, call)  # nobody else holds the data
        if draw:
            draw_run(project.figures, done, call)
    _hand_over(failed, undelivered)
    return done


def _of_what_is_there(request: ExportOptions, part: Run) -> ExportOptions | None:
    """An export of a run that stopped early, without the variables the run does not hold.

    Parameters
    ----------
    request : ExportOptions
        Export asked by the project, from `[[export]]`.
    part : Run
        Run that stopped before the solve.

    Returns
    -------
    ExportOptions | None
        Same export for the variables that are there, None when there is none. A warning names the
        others.
    """
    asked, there = variables_of(request), set(available(part)["name"])
    held = [name for name in asked if name in there]
    if held == asked:
        return request
    lost = ", ".join(name for name in asked if name not in there)
    warn(f"not exported, the run stops before it or was not asked for it: {lost}")
    return request.model_copy(update={"variable": held}) if held else None


def record_solved(
    prepared: Prepared,
    solved: Sim | None,
    facts: Mapping[str, Any],
    scores: pd.DataFrame | None = None,
    *,
    force: bool = False,
    undelivered: list[Exception] | None = None,
) -> Run:
    """The run of a project whose Model is built and whose flow is solved, a trial for instance.

    Everything but the solve is the one of `run`: the claim, the key, the results, the transports,
    the seal. The caller draws the figures. `facts` go in the seal and `scores` in the table `metrics`. Without `solved`, the flow
    is solved.

    Parameters
    ----------
    prepared : Prepared
        Project with its built Model. From `pipeline.prepare.prepare_model` or set in
        `pipeline.trial.record_trial`.
    solved : Sim | None
        The flow already solved, None to solve it here. Set in `pipeline.trial.record_trial`.
    facts : Mapping[str, Any]
        Facts that go in the seal.
    scores : pd.DataFrame | None, optional
        Rows of the table `metrics`. From `calibration.targets.score_rows`.
    force : bool, optional
        Solve even when a completed run has the same solution.
    undelivered : list[Exception] | None, optional
        List that collects the failed deliveries. None raises the first one. Set in
        `pipeline.calibrate.promote`.

    Returns
    -------
    Run
        Sealed run.
    """
    project = prepared.project
    asked = Asked(None, force, resume=False, solved=solved, facts=facts, scores=scores)
    done, _ = _play(project, prepared.call, asked, project.run.name, prepared=prepared)
    failed: list[Exception] = []
    for request in project.export:
        if reaches(done, request.time, request.period):
            export(done, request, prepared.call, undelivered=failed)
    _hand_over(failed, undelivered)
    return done


def _hand_over(failed: list[Exception], to: list[Exception] | None) -> None:
    """Give the failed deliveries to the caller that collects them, else raise the first one.

    Parameters
    ----------
    failed : list[Exception]
        Errors of the deliveries that failed. Set in `pipeline.run.record_solved` or
        `pipeline.run.run`.
    to : list[Exception] | None
        List of the caller that collects them, None to raise the first one.
    """
    if to is not None:
        to.extend(failed)
    elif failed:
        raise failed[0]


def shared_time(call: Call) -> Call:
    """The call with an end: the site, the data and every solve of the run share its seconds.

    Parameters
    ----------
    call : Call
        Bounds of the run, whose seconds start to count here. From `ProjectBase.call`.

    Returns
    -------
    Call
        Call with a deadline when its bounds give seconds, else unchanged.
    """
    if call.bounds.seconds is None or call.deadline is not None:
        return call
    return dataclasses.replace(call, deadline=time.monotonic() + call.bounds.seconds)


def _play_windows(project: ProjectBase, call: Call, asked: Asked) -> Run:
    """The windows of a chain, one after the other. A completed one is not solved again.

    Parameters
    ----------
    project : ProjectBase
        Project cut in windows by [run] chunk.
    call : Call
        Bounds of the run. Set in `pipeline.run.run`.
    asked : Asked
        What the caller of `run` asked, the same for each window. Set in `pipeline.run.run`.

    Returns
    -------
    Run
        Run of the last window.

    Raises
    ------
    PipelineError
        When resume is asked and no window failed or was stopped.
    SolverError
        When a forcing function is given.
    """
    if asked.forcing is not None:
        raise SolverError(
            "a forcing function counts its time from the start of the run, which a run in windows "
            "does not have: remove [run] chunk or write the forcing in the model",
            code="E407",
        )
    cuts = windows(time_of(project.run), project.run.chunk)
    names = [f"{project.run.name}_w{k:0{len(str(len(cuts)))}d}" for k in range(1, len(cuts) + 1)]
    root = Path(call.root)
    if asked.resume and not any(unfinished(root, name) for name in names):
        raise PipelineError(
            f"no window of {project.run.name} failed or was stopped, run it without --resume",
            code="E504",
        )
    prepared, previous, chain = None, None, None
    for index, (name, periods) in enumerate(zip(names, cuts, strict=True), start=1):
        window = Window(index, len(cuts), periods, chain, previous)
        again = dataclasses.replace(asked, resume=asked.resume and bool(unfinished(root, name)))
        previous, prepared = _play(project, call, again, name, window, prepared)
        chain = chain or previous.run_id
    return previous


def play_window(
    project: ProjectBase, call: Call, index: int, model: Model | None, previous: Run | None
) -> Run:
    """One window of a chain alone, under the name of the project, from the run before it.

    Parameters
    ----------
    project : ProjectBase
        Project cut in windows by [run] chunk. Set in `pipeline.replay.replay`.
    call : Call
        Bounds of the run. Set in `pipeline.replay.replay`.
    index : int
        Rank of the window in its chain, from 1. From `Run.provenance`.
    model : Model | None
        Model of the project changed by a script, None to take the one of the project, from
        `runs.identity.edited` in a replay.
    previous : Run | None
        Run the window starts from, None for the first window, from `pipeline.replay.before`.

    Returns
    -------
    Run
        Run of the window.
    """
    cuts = windows(time_of(project.run), project.run.chunk)
    chain = None if previous is None else previous.provenance()["chain"]["id"]
    window = Window(index, len(cuts), cuts[index - 1], chain, previous)
    asked = Asked(model, force=True, resume=False)
    return _play(project, call, asked, project.run.name, window)[0]


def _play(
    project: ProjectBase,
    call: Call,
    asked: Asked,
    name: str,
    window: Window | None = None,
    prepared: Prepared | None = None,
) -> tuple[Run, Prepared]:
    """One run folder, from its claim to its seal. Give the run, and what was prepared.

    Parameters
    ----------
    project : ProjectBase
        Project to play.
    call : Call
        Bounds of the run.
    asked : Asked
        What the caller of `run` asked, the same for each window.
    name : str
        Name of the run folder.
    window : Window | None, optional
        Window to solve, None for a run in one piece. Set in `pipeline.run._play_windows` or
        `pipeline.run.play_window`.
    prepared : Prepared | None, optional
        Steps already played, None to play them.

    Returns
    -------
    done : Run
        Run of the folder, or the completed run with the same solution.
    prepared : Prepared
        What was prepared.
    """
    root = Path(call.root)
    folder = reopen(root, name) if asked.resume else open_run(root, name)
    try:
        with logged(call, log_of(folder.path)) as call:
            part = "" if window is None else f", window {window.index} of {window.count}"
            note(f"run {folder.name}{part}")
            detail(f"run_id {folder.run_id}, attempt {folder.attempt}, in {folder.path}")
            return _fill(folder, project, call, asked, window, prepared)
    except BaseException as error:
        # a stop that falls between the claim and `_fill` ends the run too
        if folder.path.is_dir() and status_of(folder.path) == "running":
            fail(folder, error)
        raise


def _fill(
    folder: RunFolder,
    project: ProjectBase,
    call: Call,
    asked: Asked,
    window: Window | None,
    prepared: Prepared | None,
) -> tuple[Run, Prepared]:
    """The work of `_play` in the folder it claimed.

    Parameters
    ----------
    folder : RunFolder
        Run folder claimed for this run, from `runs.folder.open_run` or `runs.folder.reopen`.
    project : ProjectBase
        Project to play.
    call : Call
        Bounds of the run. Set in `pipeline.run._play`.
    asked : Asked
        What the caller of `run` asked, the same for each window.
    window : Window | None
        Window to solve, None for a run in one piece. Set in `pipeline.run._play_windows` or
        `pipeline.run.play_window`.
    prepared : Prepared | None
        Steps already played, None to play them.

    Returns
    -------
    done : Run
        Run of the folder, or the completed run with the same solution.
    prepared : Prepared
        What was prepared.
    """
    call = dataclasses.replace(
        call,
        stop_flag=call.stop_flag or stop_flag_of(folder.path),
        clock=call.clock if call.clock.on else Clock(),
        pulse=lambda: beat(folder),
    )
    works: list[tuple[Path | None, str]] = []  # each work folder with its transport label
    try:
        atomic_write_text(folder.path / "config.toml", project_text(project))
        if moved := moved_keys(project):
            note(
                f"keys away from their default: {', '.join(f'{k} = {v}' for k, v in moved.items())}"
            )
        for network, words in exits_said(project.model).items():
            note(f"stream {network}: {words}")
        until = project.run.last_step
        prepared = prepared or prepare_inputs(project, call, until or "data")
        prepared = dataclasses.replace(prepared, call=call)
        identity = Identity.of(prepared, window)
        # a changed Model is compared with the one the project gives, so that one is built first
        if asked.model is not None:
            prepared = prepared if prepared.model is not None else prepare_model(prepared)
            edits = edits_between(prepared.model, asked.model, changed(prepared.model, asked.model))
            write_edits(folder.path, edits)
            identity = dataclasses.replace(identity, edits=edits)
        # a function has no digest, so a run it forces is never taken for another one
        folder.key = None if asked.forcing is not None else identity.key()
        if folder.key is None or asked.force:
            write_outcome(folder, "running")
            twin = None
        else:
            answer = asked.facts.get("calibration")
            try:
                twin = same_solution(folder, project.run.keep_solver_files, answer)
            except PipelineError:  # another process solves it now, this folder holds nothing yet
                if not asked.resume:
                    withdraw(folder)
                raise
        if twin is not None and not asked.resume:
            withdraw(folder)
            note(f"the same solution is in {twin.name}, nothing is solved")
            return open_folder(twin), prepared
        if until in ("mesh", "model") or (until is None and prepared.model is None):
            prepared = prepare_model(prepared, until or "model")
        if until is None:
            solved = dataclasses.replace(prepared, model=model_to_solve(prepared, asked, window))
            identity.write(folder, solved, forced=asked.forcing is not None)
            _solve_and_record(folder, solved, works, asked)
        else:
            identity.write(folder, prepared, forced=False)
            with doing(call, "record"):
                record_prepared(folder, prepared)
            folder.facts |= {"until": until, "area_km2": area_of(prepared.site)}
            if prepared.step is not None and prepared.step.refused:
                folder.facts |= {"missing": prepared.step.refused}
        write_readme(folder.path, folder.name, project.study)
        write_profile(folder, call.clock)
        folder.facts |= asked.facts
        with doing(call, "seal"):
            seal(folder)
    except BaseException as error:
        for work, label in works:
            # a failed run keeps the files of its solvers, the listing says why it failed
            kept = keep_solver(folder, work, keep=True, label=label)
            if isinstance(error, HmpError) and (words := last_lines(kept)):
                note(words)
            if kept is not None and isinstance(error, HmpError):
                error.message = error.message.replace(str(work), str(kept))
        if folder.path.is_dir():
            write_profile(folder, call.clock)
            fail(folder, error)
        raise
    return open_folder(folder.path), prepared


def model_to_solve(prepared: Prepared, asked: Asked, window: Window | None) -> Model:
    """The Model of the project, or the one of the script, cut to the window it is solved on.

    Parameters
    ----------
    prepared : Prepared
        Project with its built Model. Set in `pipeline.run._fill`.
    asked : Asked
        What the caller of `run` asked, the same for each window.
    window : Window | None
        Window to solve, None for a run in one piece. Set in `pipeline.run._play_windows` or
        `pipeline.run.play_window`.

    Returns
    -------
    Model
        Model to solve. A window after the first starts from the last state of the run before.
    """
    model = asked.model if asked.model is not None else prepared.model
    if window is None:
        return model
    model = window_of(model, window.periods)
    if window.previous is None:
        return model
    state = state_of(window.previous, [lake.id for lake in model.lakes])
    return dataclasses.replace(model, initial=state)


# -- what the solution depends on -------------------------------------------------------------


@dataclass(frozen=True)
class Identity:
    """What the solution of a run depends on, gathered once its inputs are known.

    Parameters
    ----------
    options : dict
        SI values of the sections that move a number.
    inputs : list[dict]
        Path, size and SHA-256 of each input file, from `runs.identity.input_rows`.
    binaries : tuple[Path, ...]
        Paths of the programs and libraries the solvers run.
    parents : list[dict]
        Runs this one starts from, from `pipeline.run.parent_row`.
    chain : dict | None, optional
        run_id of the first window, rank and number of windows, None for a run in one piece.
    edits : Edits | None, optional
        What a script changed in the Model, None when nothing changed.
    """

    options: dict
    inputs: list[dict]
    binaries: tuple[Path, ...]
    parents: list[dict]
    chain: dict | None = None
    edits: Edits | None = None

    @classmethod
    def of(cls, prepared: Prepared, window: Window | None = None) -> Identity:
        """The options, the files, the solvers and the parent runs of a prepared project.

        Parameters
        ----------
        prepared : Prepared
            Project whose inputs are known.
        window : Window | None, optional
            Window to solve, None for a run in one piece.

        Returns
        -------
        Identity
            Identity of the solution.
        """
        project, root = prepared.project, Path(prepared.call.root)
        options = {name: _dump(getattr(project, name)) for name in SOLUTION_SECTIONS}
        options["data"].pop("folder")  # where the files sit changes no number, their bytes do
        options["data"].pop("network")  # how the files are downloaded changes no number either
        options["run"] = project.run.model_dump(mode="json", include=set(SOLUTION_RUN_KEYS))
        options["run"]["storage"] = project.run.storage.model_dump(include=STORAGE_KEYS)
        until = project.run.last_step
        if until is not None:  # a run that stops early is never taken for the solved one
            options["run"]["until"] = until
        if prepared.step is not None and prepared.step.refused:
            options["run"]["missing"] = sorted(prepared.step.refused)  # played again, it may load
        brought = [*prepared.site.files]
        if prepared.step is not None:
            brought = [f for loaded in prepared.step.loaded.values() for f in loaded.paths]
        named = files_named([getattr(project, name) for name in SOLUTION_SECTIONS], root)
        modules = [module_of(project.solver.name), *(m for _, m, _ in transports_of(project))]
        parents, chain = [], None
        if window is not None:
            options["window"] = window.index
            chain = {"id": window.chain, "index": window.index, "count": window.count}
        if window is not None and window.previous is not None:
            parents = [parent_row(window.previous)]
        if until not in ("site", "data"):
            parents += parents_named(project, root, start=not parents)
        # nothing is solved after `until`, so no program is needed, nor written in the key
        programs = [name for module in modules for name in binaries_of(module)]
        return cls(
            options,
            input_rows([*brought, *named], root),
            tuple(bin_dir() / name for name in programs) if until is None else (),
            parents,
            chain,
        )

    def key(self) -> str:
        """The solution key.

        Returns
        -------
        str
            Digest of the options, the inputs, the binaries, the parents and the edits.
        """
        edits = None if self.edits is None else self.edits.digest
        return solution_key(self.options, self.inputs, self.binaries, self.parents, edits)

    def write(self, folder: RunFolder, prepared: Prepared, *, forced: bool) -> None:
        """provenance.json, before the solve, so a run that fails says what it was made of.

        Parameters
        ----------
        folder : RunFolder
            Run folder claimed for this solution.
        prepared : Prepared
            Project with its built Model.
        forced : bool
            True when a forcing function sets the run.
        """
        lost = self.edits.lost if self.edits is not None else ()
        why = f"a script changed {', '.join(lost)}" if lost else None
        project, step = prepared.project, prepared.step
        reports = {} if prepared.ground is None else ground_reports(prepared.ground)
        if step is not None:
            # the reports read the records over the whole run, not over one window
            reports |= recharge_reports(
                project, prepared.site, step, time_of(project.run), prepared.soil
            )
        document = {
            "run_id": folder.run_id,
            "solution_key": folder.key,
            "options": self.options,  # the defaults too, which another version may change
            "origin": "project" if self.edits is None and not forced else "script",
            "replayable": {"ok": why is None, "why": why},
            "inputs": _with_licences(self.inputs, prepared),
            "binaries": {b.name: sha256_file(b) for b in self.binaries if b.is_file()},
            "parents": self.parents,
            "chain": self.chain and self.chain | {"id": self.chain["id"] or folder.run_id},
            "reports": reports,
        }
        write_provenance(folder.path, document)


def binaries_of(module: ModuleType) -> list[str]:
    """The file names of the programs and the libraries a solver runs.

    Parameters
    ----------
    module : ModuleType
        Solver module, which lists its programs in `BINARIES`. Set in `pipeline.run.Identity.of`.

    Returns
    -------
    list[str]
        File names, with the form of the platform.
    """
    return [binary_name(b, library=b.startswith("lib")) for b in getattr(module, "BINARIES", ())]


def parents_named(project: ProjectBase, root: Path, *, start: bool = True) -> list[dict]:
    """Give the rows of the runs a project names.

    The run of its start state is taken with `start`, and the ones that refine its mesh always.

    Parameters
    ----------
    project : ProjectBase
        Project whose [model.initial] run and [[mesh.zones]] run are read. From `Prepared.project`
        or set in `pipeline.calibrate._asked`.
    root : Path
        Root of the project, which holds `runs/`. From `Call.root`.
    start : bool, optional
        True to take the run of the start state. Set in `pipeline.run.Identity.of`.

    Returns
    -------
    list[dict]
        One row per parent run.
    """
    parents = []
    if start and project.model.initial.run is not None:
        parents.append(parent_row(run_named(project.model.initial.run, root)))
    for zone in project.mesh.zones:
        if zone.run is not None:
            parents.append(parent_row(run_named(zone.run, root, "[[mesh.zones]] run")))
    return parents


def parent_row(parent: Run) -> dict:
    """A run another one starts from: its place, its id, and the digest of its seal.

    Parameters
    ----------
    parent : Run
        Completed run another one starts from.

    Returns
    -------
    dict
        Its name, its run_id and the digest of its seal.
    """
    seal_of = refuse_unfinished(parent).path / "manifest.json"
    return {"run": parent.name, "run_id": parent.run_id, "seal": sha256_file(seal_of)}


def _dump(section: object) -> object:
    """The SI values of a section, in the types of JSON.

    Parameters
    ----------
    section : object
        Options of one section, or a dict of them. Set in `pipeline.run.Identity.of`.

    Returns
    -------
    object
        SI values in the types of JSON.
    """
    if isinstance(section, dict):
        return {name: _dump(value) for name, value in section.items()}
    return section.model_dump(mode="json")


def _with_licences(inputs: list[dict], prepared: Prepared) -> list[dict]:
    """The input rows, with the source and the licence of the ones a data source brought.

    Parameters
    ----------
    inputs : list[dict]
        Input rows, from `runs.identity.input_rows`.
    prepared : Prepared
        Site and loaded data of the run, with the provenance of their files.

    Returns
    -------
    list[dict]
        Rows with the source and the licence of the files a data source brought.
    """
    brought = [prepared.site.provenance]
    if prepared.step is not None:
        brought += [loaded.provenance for loaded in prepared.step.loaded.values()]
    known = {
        entry.sha256: {"source": entry.source, "license": entry.license}
        for entries in brought
        for entry in entries
    }
    return [row | known.get(row["sha256"], {}) for row in inputs]


# -- the solve --------------------------------------------------------------------------------


def _time_left(call: Call) -> Call:
    """The call with the seconds the run has left, for one more solve.

    Parameters
    ----------
    call : Call
        Bounds of the run, with its deadline. From `Prepared.call`.

    Returns
    -------
    Call
        Call whose seconds are the ones left before the deadline.

    Raises
    ------
    SolverError
        When the run used all its seconds.
    """
    if call.deadline is None:
        return call
    left = call.deadline - time.monotonic()
    if left <= 0:
        raise SolverError(
            f"the run used its {call.bounds.seconds:g} s, give it more seconds", code="E402"
        )
    return dataclasses.replace(call, bounds=dataclasses.replace(call.bounds, seconds=left))


def _solve_and_record(folder: RunFolder, prepared: Prepared, works: list, asked: Asked) -> None:
    """Solve the flow then its transports, and write their results in the folder.

    `works` receives each work folder before its solver starts, so a failure keeps the files.

    Parameters
    ----------
    folder : RunFolder
        Run folder claimed for this run, from `runs.folder.open_run` or `runs.folder.reopen`.
    prepared : Prepared
        Project with the Model to solve. Set in `pipeline.run._fill`.
    works : list
        List that receives each work folder with its transport label before its solver starts, so a
        failure keeps the files. Set in `pipeline.run._fill`.
    asked : Asked
        What the caller of `run` asked, the same for each window.
    """
    project, call, model = prepared.project, prepared.call, prepared.model
    solver, options = solver_of(project)
    built = asked.solved or solve(model, solver, options, _time_left(call), build_only=True)
    works.append((built.folder, ""))
    try:
        flow = asked.solved or play(built, asked.on_step, asked.forcing)
    finally:
        # what a function set is part of the run, also when the solver then fails
        applied = None if built.folder is None else built.folder / APPLIED_FORCING
        if applied is not None and applied.is_file():
            shutil.copy2(applied, folder.path / APPLIED_FORCING)
    with doing(call, "record"):
        source = asked.facts.get("calibration") or asked.facts.get("trial") or {}
        store = record(folder, prepared, flow, source.get("fitted", ()))
        if asked.scores is not None:
            store.write_table("metrics", asked.scores)
    for label, module, chosen in transports_of(project):
        check_stop(call)
        one = solve(
            model, module, chosen, _time_left(call), upstream=(flow,), label=label, build_only=True
        )
        works.append((one.folder, label))
        one = play(one)
        with doing(call, "record"):
            read(one, store)
    while works:
        work, label = works.pop()
        keep_solver(folder, work, keep=project.run.keep_solver_files, label=label)
