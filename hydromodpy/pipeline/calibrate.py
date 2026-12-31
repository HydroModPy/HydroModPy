"""Play the [calibration] of a project: its phases, one after the other, on one site or on many.

    session = calibrate(load("project.toml"))
    session.values                      # {"K": 2.1e-05, "Sy": 0.04}

A phase looks for some parameters on some targets (`calibration/options.py`). Its trials run in
processes that stay alive (`calibration/workers.py`), `pipeline/trial.py` plays one, and the method
that proposes them knows nothing of a model (`calibration/method.py`). The values a phase finds are
fixed in the next ones. Its best trial becomes an ordinary run without a new solve.

On several sites, the ones that share no parameter are searched one by one, side by side. When they
share one, a trial is played on all of them and its cost is the weighted mean of their costs. One
site that fails makes the trial fail: a mean over the sites that are left would favour the values that
break the hard ones.

Everything is in the session folder (`calibration/journal.py`): a session that stopped goes on, and a
point already solved is never solved again.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Callable, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any

import numpy as np

from hydromodpy.calibration.journal import (
    Journal,
    Session,
    lines_of,
    open_journal,
    open_session,
)
from hydromodpy.calibration.methods import default_method, method_named
from hydromodpy.calibration.options import (
    CalibrationOptions,
    PhaseOptions,
    ReportNumbers,
    method_of,
)
from hydromodpy.calibration.parameters import Parameter, Space
from hydromodpy.calibration.report import report_of
from hydromodpy.calibration.search import Search
from hydromodpy.calibration.sharing import Shared, is_shared, shared
from hydromodpy.calibration.starts import far_apart
from hydromodpy.calibration.targets import MEAN_RECHARGE, check_the_exits, is_signed
from hydromodpy.calibration.workers import Workers
from hydromodpy.call import Call, Clock, StopRequested, profile_table, stop_flag_of
from hydromodpy.config.load import laid_over, project_of, read
from hydromodpy.config.quantities import quantities_of, quantity_named
from hydromodpy.config.schema import Document, ProjectBase
from hydromodpy.config.write import project_text, tables_of
from hydromodpy.errors import ConfigError, HmpError, NotFoundError, UsageError
from hydromodpy.events import doing, logged, note, warn
from hydromodpy.io import atomic_write_text, sha256_file, sha256_value
from hydromodpy.pipeline.figures import draw_asked, draw_run, write_report
from hydromodpy.pipeline.prepare import prepare_inputs, prepare_model
from hydromodpy.pipeline.run import parents_named, record_solved
from hydromodpy.pipeline.search import Group, Stage, refuse_no_sign, search_group, starts_of
from hydromodpy.pipeline.trial import (
    Brief,
    bounds_in_si,
    fixed_values,
    forget_case,
    open_bench,
    phase_document,
    prepare_case,
    with_values,
    written_value,
)
from hydromodpy.runs.export import check_destinations, targets_of
from hydromodpy.runs.folder import log_of, now, stem_of
from hydromodpy.runs.identity import packages, source_digest
from hydromodpy.runs.run import Run
from hydromodpy.runs.run import open as open_run
from hydromodpy.scoring import source_of_metric


# %% playing a calibration
@dataclass(frozen=True)
class SiteProject:
    """One site of a calibration: its project, and its row in the table of the sites.

    Parameters
    ----------
    project : ProjectBase
        Project of the site.
    columns : Mapping[str, Any], optional
        Row of the site in the table of the sites.
    """

    project: ProjectBase
    columns: Mapping[str, Any] = field(default_factory=dict)


def calibrate(
    project: ProjectBase,
    call: Call | None = None,
    *,
    sites: Mapping[str, SiteProject] | None = None,
    until: str | None = None,
    method: str | dict | None = None,
    max_trials: int | None = None,
    seed: int | None = None,
    parallel: int | None = None,
    keep: str | int | None = None,
    force: bool = False,
    show: bool = False,
    on_trial: Callable[[dict], None] | None = None,
) -> Session:
    """Play the calibration of a project and give its session, under `sessions/` of `call.root`.

    The same question asked twice gives the completed session back, unless `force`. A session that
    stopped goes on. `until` ends after this phase. `method`, `max_trials`, `seed`, `parallel` and
    `keep` replace the ones of [calibration], and of each of its phases. [run] mode is not read, the
    name of this function says what is played. `on_trial` sees the line
    of each trial as it ends, and `show` draws them on the terminal. `sites` are the projects of
    several sites, see `campaign`.

    Parameters
    ----------
    project : ProjectBase
        Project with its `[calibration]`.
    call : Call | None, optional
        What the run may touch, the one of the project when None.
    sites : Mapping[str, SiteProject] | None, optional
        Projects of several sites by name, None for one site.
    until : str | None, optional
        Name of the last phase to play, None for `last_phase` of `[calibration]`.
    method : str | dict | None, optional
        Method that replaces the one of `[calibration]` and of each phase, None to keep them.
    max_trials : int | None, optional
        Number of trials that replaces the one of `[calibration]` and of each phase, None to keep
        it.
    seed : int | None, optional
        Seed that replaces the one of `[calibration]`, None to keep it.
    parallel : int | None, optional
        Number that replaces `parallel` of `[calibration]`, None to keep it.
    keep : str | int | None, optional
        Value that replaces `keep` of `[calibration]` and of the phases that keep runs, None to keep
        it.
    force : bool, optional
        True to play again a question already answered.
    show : bool, optional
        True to draw the trials on the terminal.
    on_trial : Callable[[dict], None] | None, optional
        Function that receives the line of each trial as it ends.

    Returns
    -------
    Session
        Session of the calibration, under `sessions/` of `call.root`.

    Raises
    ------
    ConfigError
        When the project has a `[sites]` table and `sites` is None, or a phase cannot be played.
    """
    call = project.call(call, show=show)
    options = options_of(project)
    if project.sites is not None and sites is None:
        raise ConfigError(
            "the project has a [sites] table: use hmp.run, or hmp.campaign.calibrate",
            code="E101",
        )
    given = {
        "method": method,
        "max_trials": max_trials,
        "seed": seed,
        "parallel": parallel,
        "keep": keep,
    }
    given = {name: value for name, value in given.items() if value is not None}
    options, steps = asked_of(project, until, given)
    cases = dict(sites) if sites else {project.site.name or "site": SiteProject(project)}
    _check_every_phase(options, steps, cases)
    name = options.name or f"{project.run.name}_calibration"
    question = _asked(options, steps, cases, Path(call.root))
    check_destinations(
        targets_of(project.export), call.root, call
    )  # the runs it keeps deliver their exports
    journal = open_journal(Path(call.root), name, question, force=force)
    if isinstance(journal, Session):
        if _same_files(journal.document):
            note(f"the same question is answered in {journal.path.name}, nothing is solved")
            _draw(project, journal, call)
            return journal
        journal = open_journal(Path(call.root), name, question, force=True)
    call = dataclasses.replace(call, stop_flag=call.stop_flag or stop_flag_of(journal.path))
    stop_flag_of(journal.path).unlink(missing_ok=True)
    atomic_write_text(journal.path / "config.toml", project_text(project))
    atomic_write_text(journal.path / ".gitignore", ".hmp/\n")
    clock = Clock()
    try:
        with (
            logged(call, log_of(journal.path)) as call,
            Workers(options.parallel, call, partial(open_bench, memory=options.memory)) as workers,
        ):
            stage = Stage(journal, call, options, tuple(cases), workers, clock, on_trial)
            _Play(stage, cases).phases(steps)
    except BaseException as error:
        stopped = isinstance(error, KeyboardInterrupt | StopRequested)
        words = " ".join(str(error).split()) or type(error).__name__
        journal.write(status="aborted" if stopped else "failed", error=words, ended_at=now())
        _write_report(journal)
        raise
    finally:
        if clock.totals:
            profile_table(clock).to_parquet(journal.path / "profile.parquet")
            call.clock.merge(clock)
    session = open_session(journal.path)
    _draw(project, session, call)
    return session


# %% checks before the first trial
def _check_every_phase(
    options: CalibrationOptions, steps: list[PhaseOptions], cases: Mapping[str, SiteProject]
) -> None:
    """Refuse a phase that cannot mean anything before the first one is played.

    Parameters
    ----------
    options : CalibrationOptions
        Calibration options, from `[calibration]`.
    steps : list[PhaseOptions]
        Phases to play, in order. From `pipeline.calibrate.asked_of`.
    cases : Mapping[str, SiteProject]
        Project of each site by name. Set in `pipeline.calibrate.calibrate` or
        `pipeline.calibrate.plan`.
    """
    _check_the_check_periods(options, steps)
    for case in cases.values():  # a table of sites may write the periods
        _refuse_a_check_on_fitted_days(case.project.calibration, steps)
    for phase in steps:
        name, _ = method_of(phase.method or options.method)
        if name is not None:  # else it is chosen once the targets are read
            starts_of(options, phase, name)
            signed = all(is_signed(options.targets[one]) for one in phase.targets)
            refuse_no_sign(name, phase, signed)
        targets = {name: options.targets[name] for name in phase.targets}
        documents = {site: phase_document(case.project, phase, {}) for site, case in cases.items()}
        keys = {name: options.parameters[name].key for name in phase.parameters}
        parameters = {
            site: parameters_of(site, case.project, phase, documents[site], keys)
            for site, case in cases.items()
        }
        for part in _search_parts(options, phase, cases):
            _unknowns(options, phase, {site: parameters[site] for site in part}, cases)
        if any(target.kind == "network" for target in targets.values()):
            for document in documents.values():
                check_the_exits(targets, keys.values(), project_of(document).model)


def _check_the_check_periods(options: CalibrationOptions, steps: list[PhaseOptions]) -> None:
    """Refuse a `check_period` that no target of a session or a phase would read.

    Parameters
    ----------
    options : CalibrationOptions
        Calibration options, from `[calibration]`.
    steps : list[PhaseOptions]
        Phases to play, in order. From `pipeline.calibrate.asked_of`.

    Raises
    ------
    ConfigError
        When a `check_period` has no series target to read it.
    """
    unread = {"network", "balance"}

    def kinds_of(phase: PhaseOptions) -> set[str]:
        """Give the kinds of the targets of a phase.

        Parameters
        ----------
        phase : PhaseOptions
            Phase of the calibration. Set in `pipeline.calibrate._check_the_check_periods`.

        Returns
        -------
        set[str]
            Set of target kinds.
        """
        return {options.targets[name].kind for name in phase.targets}

    # the key of the session is for every phase written, also when a call plays only the first ones
    if options.check_period is not None and all(kinds_of(p) <= unread for p in options.steps()):
        raise ConfigError(
            "[calibration] check_period is read on a series, no phase has one: remove it",
            code="E101",
        )
    for phase in steps:
        if phase.check_period is not None and kinds_of(phase) <= unread:
            raise ConfigError(
                f"the phase {phase.name} has a check_period and no series target to read it: "
                "remove it",
                code="E101",
            )


def _refuse_a_check_on_fitted_days(options: CalibrationOptions, steps: list[PhaseOptions]) -> None:
    """Refuse a `check_period` that holds days its phase fits: its score would test nothing.

    Parameters
    ----------
    options : CalibrationOptions
        Calibration options of one site, from its `[calibration]`.
    steps : list[PhaseOptions]
        Phases to play, in order. From `pipeline.calibrate.asked_of`.

    Raises
    ------
    ConfigError
        When a `check_period` shares a day with the period of a series target.
    """
    for phase in steps:
        for name in phase.targets:
            target = options.targets[name]
            if target.kind != "series" or not isinstance(target.observed, str):
                continue
            beside = phase.check_period or target.check_period or options.check_period
            fitted = phase.period or target.period or options.period
            if beside is not None and _overlap(fitted, beside):
                days = "the whole record" if fitted is None else f"{fitted[0]} to {fitted[1]}"
                raise ConfigError(
                    f"the check_period of target {name}, {beside[0]} to {beside[1]}, holds days the "
                    f"phase {phase.name} fits ({days}): write a period that ends before it or starts "
                    "after it",
                    code="E101",
                )


def _overlap(fitted: tuple | None, beside: tuple) -> bool:
    """Tell whether two periods share a day; None on a side leaves it open.

    Parameters
    ----------
    fitted : tuple | None
        First and last day fitted, None for the whole record. Set in
        `pipeline.calibrate._refuse_a_check_on_fitted_days`.
    beside : tuple
        First and last day scored beside. Set in
        `pipeline.calibrate._refuse_a_check_on_fitted_days`.

    Returns
    -------
    bool
        True when a day is in both.
    """
    if fitted is None:
        return True
    (first, last), (start, end) = (
        [None if day is None else np.datetime64(str(day), "D") for day in days]
        for days in (fitted, beside)
    )
    return (last is None or start is None or start <= last) and (
        first is None or end is None or first <= end
    )


# %% the searches of a phase
def _search_parts(
    options: CalibrationOptions, phase: PhaseOptions, cases: Mapping[str, SiteProject]
) -> list[list[str]]:
    """The sites of each search of a phase: all together when they share a parameter.

    Parameters
    ----------
    options : CalibrationOptions
        Calibration options, from `[calibration]`.
    phase : PhaseOptions
        Phase to search.
    cases : Mapping[str, SiteProject]
        Project of each site by name.

    Returns
    -------
    list[list[str]]
        Site names of each search.

    Raises
    ------
    ConfigError
        When a phase mixes shared parameters and parameters of one site.
    """
    pooled = [is_shared(options.parameters[name]) for name in phase.parameters]
    if len(cases) > 1 and any(pooled) and not all(pooled):
        alone = [n for n, one in zip(phase.parameters, pooled, strict=True) if not one]
        raise ConfigError(
            f"the phase {phase.name} looks for {', '.join(alone)} on each site beside a value "
            "the sites share: put them in two phases",
            code="E101",
        )
    return [list(cases)] if len(cases) == 1 or any(pooled) else [[site] for site in cases]


def _unknowns(
    options: CalibrationOptions,
    phase: PhaseOptions,
    parameters: Mapping[str, Mapping[str, Parameter]],
    cases: Mapping[str, SiteProject],
) -> Shared:
    """What the search of some sites looks for.

    Parameters
    ----------
    options : CalibrationOptions
        Calibration options, from `[calibration]`.
    phase : PhaseOptions
        Phase to search.
    parameters : Mapping[str, Mapping[str, Parameter]]
        Parameters of each site of the search, by site then by name.
    cases : Mapping[str, SiteProject]
        Project of each site by name.

    Returns
    -------
    Shared
        What the search of these sites looks for.
    """
    chosen = {name: options.parameters[name] for name in phase.parameters}
    columns = {site: cases[site].columns for site in parameters}
    return shared(chosen, parameters, columns)


def _draw(project: ProjectBase, session: Session, call: Call) -> None:
    """The figures of the runs a session kept, then the ones of the session.

    Parameters
    ----------
    project : ProjectBase
        Project, read for `[figures]`.
    session : Session
        Session of the calibration. From `calibration.journal.open_session` or set in
        `pipeline.calibrate.calibrate`.
    call : Call
        What the run may touch. Set in `pipeline.calibrate.calibrate`.
    """
    if not (project.figures.draw or project.figures.report):
        return
    kept = [session.path.parent.parent / "runs" / name for name in session.runs()]
    for folder in kept:
        if folder.is_dir():  # a run of a former session may have been removed since
            draw_run(project.figures, open_run(folder), call)
    with doing(call, "figures"):
        draw_asked(project.figures, "session", session, session.path / "figures")
        write_report(project.figures, session, session.path / "figures")


# %% what is asked
def options_of(project: ProjectBase) -> CalibrationOptions:
    """The [calibration] of a project, with the key and the scale of each parameter.

    Parameters
    ----------
    project : ProjectBase
        Project to read.

    Returns
    -------
    CalibrationOptions
        The `[calibration]` section, where no parameter lacks its key or its scale.

    Raises
    ------
    ConfigError
        When the project has no `[calibration]`.
    """
    if project.calibration is None:
        raise ConfigError(
            "the project has no [calibration], write its parameters and its targets", code="E102"
        )
    return _with_keys(project, project.calibration)


def _with_keys(project: ProjectBase, options: CalibrationOptions) -> CalibrationOptions:
    """Write the key and the scale of the parameters that leave them to the quantity they name.

    Parameters
    ----------
    project : ProjectBase
        Project that holds the quantities.
    options : CalibrationOptions
        Calibration options. Set in `pipeline.calibrate.options_of` or
        `pipeline.calibrate.asked_of`.

    Returns
    -------
    CalibrationOptions
        The same options, with a key and a scale in every parameter.

    Raises
    ------
    ConfigError
        When a name finds no quantity or several, or when two parameters write the same key.
    """
    scales = {q.key: q.scale for q in quantities_of(project)}
    out, writers = {}, {}
    for name, one in options.parameters.items():
        key = one.key or quantity_named(project, name).key
        place = key.removesuffix(".value")
        if place in writers:
            raise ConfigError(
                f"the parameters {writers[place]} and {name} both write {place}, keep one",
                code="E101",
            )
        writers[place] = name
        scale = one.scale or scales.get(place, "linear")
        out[name] = one.model_copy(update={"key": key, "scale": scale})
    return options.model_copy(update={"parameters": out})


def asked_of(
    project: ProjectBase, until: str | None, given: Mapping[str, Any]
) -> tuple[CalibrationOptions, list[PhaseOptions]]:
    """The [calibration] of a project and the phases to play, with what the caller replaces.

    Parameters
    ----------
    project : ProjectBase
        Project with its `[calibration]`.
    until : str | None
        Name of the last phase to play, None for all of them.
    given : Mapping[str, Any]
        Keys of `[calibration]` that the caller replaces, with their values. Set in
        `pipeline.calibrate.calibrate` or `pipeline.calibrate.plan`.

    Returns
    -------
    options : CalibrationOptions
        Calibration options with the replaced keys.
    steps : list[PhaseOptions]
        Phases to play.
    """
    written = options_of(project)
    # only what is replaced is read again: a duration once read is no longer a text with its unit
    about = {"parameters": written.parameters, "targets": written.targets}
    read_again = CalibrationOptions.model_validate(about | dict(given))
    options = written.model_copy(update={name: getattr(read_again, name) for name in given})
    options = _with_keys(project, options)
    return options, _steps_until(options, until or options.last_phase, given)


def _steps_until(
    options: CalibrationOptions, until: str | None, given: Mapping[str, Any]
) -> list[PhaseOptions]:
    """The phases to play, with what the caller replaces.

    Parameters
    ----------
    options : CalibrationOptions
        Calibration options with what the caller replaces. Set in `pipeline.calibrate.asked_of`.
    until : str | None
        Name of the last phase to play, None for all of them.
    given : Mapping[str, Any]
        Keys of `[calibration]` that the caller replaces, with their values. Set in
        `pipeline.calibrate.calibrate` or `pipeline.calibrate.plan`.

    Returns
    -------
    list[PhaseOptions]
        Phases to play, in order.

    Raises
    ------
    ConfigError
        When `until` names no phase.
    """
    over = {k: v for k, v in given.items() if k in ("method", "max_trials")}
    steps = [phase.model_copy(update=over) for phase in options.steps()]
    if "keep" in given:  # of the last phase, and of the others that keep some
        steps = [
            phase if phase.keep is None else phase.model_copy(update={"keep": given["keep"]})
            for phase in steps
        ]
    if until is None:
        return steps
    names = [phase.name for phase in steps]
    if until not in names:
        raise ConfigError(f"no phase {until}, there is {', '.join(names)}", code="E101")
    return steps[: names.index(until) + 1]


def _asked(
    options: CalibrationOptions,
    steps: list[PhaseOptions],
    cases: Mapping[str, SiteProject],
    root: Path,
) -> str:
    """The digest of what is asked: how it is played changes nothing, unless a method streams.

    Parameters
    ----------
    options : CalibrationOptions
        Calibration options, from `[calibration]`.
    steps : list[PhaseOptions]
        Phases to play, in order. From `pipeline.calibrate.asked_of`.
    cases : Mapping[str, SiteProject]
        Project of each site by name. Set in `pipeline.calibrate.calibrate`.
    root : Path
        Folder where the parent runs are found. From `Call.root`.

    Returns
    -------
    str
        SHA-256 digest of the question.
    """
    streams = any(_method_streams(options, phase) for phase in steps)
    how = {"parallel", "trial_limit", "memory", "last_phase"} - ({"parallel"} if streams else set())
    return sha256_value(
        {
            "options": options.model_dump(mode="json", exclude=how),
            "phases": [phase.model_dump(mode="json") for phase in steps],
            "metrics": [source_of_metric(target.metric) for target in options.targets.values()],
            "sites": {
                name: [_alone(case.project), {k: str(v) for k, v in case.columns.items()}]
                for name, case in cases.items()
            },
            "parents": {n: parents_named(case.project, root) for n, case in cases.items()},
            "code": source_digest(),
            "packages": packages(),
        }
    )


def _method_streams(options: CalibrationOptions, phase: PhaseOptions) -> bool:
    """Tell whether the method of a phase streams.

    Parameters
    ----------
    options : CalibrationOptions
        Calibration options, from `[calibration]`.
    phase : PhaseOptions
        Phase of the calibration. Set in `pipeline.calibrate._asked`.

    Returns
    -------
    bool
        True when the method of the phase streams.
    """
    name, _ = method_of(phase.method or options.method)
    return name is not None and method_named(name)[1].streams


def _alone(project: ProjectBase) -> dict:
    """Give the tables of a project without `[calibration]`, `[figures]` and `[sites]`.

    Parameters
    ----------
    project : ProjectBase
        Project to read. Set in `pipeline.calibrate._asked`.

    Returns
    -------
    dict
        Tables of the project.
    """
    tables = dict(tables_of(project))
    # a calibration asked by its mode or by a script is the same search
    tables["run"] = {k: v for k, v in tables.get("run", {}).items() if k not in ("mode", "until")}
    return {k: v for k, v in tables.items() if k not in ("calibration", "figures", "sites")}


def _same_files(document: Mapping[str, Any]) -> bool:
    """Whether the data files a completed session read are still the same.

    Parameters
    ----------
    document : Mapping[str, Any]
        Content of the `session.json` of a session. Set in `pipeline.calibrate.calibrate`.

    Returns
    -------
    bool
        False when a data file that still exists has changed.
    """
    for row in document.get("sources", []):
        file = Path(row["file"])
        if file.is_file() and sha256_file(file) != row["sha256"]:
            return False
    return True


# %% the phases


@dataclass
class _Play:
    """A session being played.

    Parameters
    ----------
    stage : Stage
        Journal, call, options and workers of the session.
    cases : dict[str, SiteProject]
        Project of each site by name.
    found : dict[str, dict[str, float]], optional
        Values the next phases read, by site then by key, in SI.
    answer : dict[str, dict[str, float]], optional
        The same, with the values that the next phases do not read.
    written : dict[str, dict], optional
        `answer` as the project writes it.
    runs : dict[str, str], optional
        Run of the last answer of each site.
    doubts : list[str], optional
        Doubts about the measurements.
    """

    stage: Stage
    cases: dict[str, SiteProject]
    found: dict[str, dict[str, float]] = field(default_factory=dict)  # site -> key -> SI value
    answer: dict[str, dict[str, float]] = field(default_factory=dict)  # the same, with the values
    # that the next phases do not read
    written: dict[str, dict] = field(default_factory=dict)  # `answer` as the project writes it
    runs: dict[str, str] = field(default_factory=dict)  # site -> the run of the last answer
    doubts: list[str] = field(default_factory=list)  # about the measurements

    @property
    def options(self) -> CalibrationOptions:
        """The [calibration] of the session."""
        return self.stage.options

    @property
    def journal(self) -> Journal:
        """The folder of the session."""
        return self.stage.journal

    def phases(self, steps: list[PhaseOptions]) -> None:
        """Play the phases in their order, and write what each one found.

        Parameters
        ----------
        steps : list[PhaseOptions]
            Phases to play, in order.
        """
        self.found = {site: {} for site in self.cases}
        self.answer = {site: {} for site in self.cases}
        self.written = {site: {} for site in self.cases}
        self.seen = {site: set() for site in self.cases}  # the days the values kept were fitted on
        ended: dict[str, str] = {}
        rows: list[dict] = []
        self.journal.write(
            phases=rows, runs={}, sources=[], warnings=[], sites=list(self.cases), keys=self.keys
        )
        for rank, phase in enumerate(steps):
            if phase.after is not None and ended[phase.after] != "completed":
                rows.append(
                    {
                        "name": phase.name,
                        "status": "skipped",
                        "says": f"{phase.after} did not end by its own rule",
                    }
                )
                self.journal.write(phases=rows)
                ended[phase.name] = "skipped"
                continue
            row = self._phase(phase, last=rank == len(steps) - 1)
            ended[phase.name] = row["status"]
            rows.append(row)
            self.journal.write(phases=rows, best=self._best(rows))
        # a run that could not be made is tried again by the next call
        lost = _unrecorded(rows)
        whole = all(status == "completed" for status in ended.values()) and not lost
        fitted = set(self.keys.values())
        self.journal.write(
            status="completed" if whole else "partial",
            ended_at=now(),
            warnings=[
                *(f"the run {name} could not be made: {why}" for name, why in lost.items()),
                *double_uses(self.options, self.journal.document["sources"]),
                *self.doubts,
                *two_answers(rows, self.options.report),
                *moved_recharge(
                    lines_of(self.journal.path), self.options.report.recharge_tolerance
                ),
                *far_streams(rows, lines_of(self.journal.path)),
                *lost_dates(rows, lines_of(self.journal.path)),
            ],
            fixed=fixed_values(next(iter(self.cases.values())).project, fitted),
        )
        _write_report(self.journal)

    def _best(self, rows: list[dict]) -> dict:
        """The answer of the session so far: every value found, by site.

        Parameters
        ----------
        rows : list[dict]
            Rows of the phases played. Set in `pipeline.calibrate._Play.phases`.

        Returns
        -------
        dict
            Every value found by site, with the cost and trial of the last phase played.
        """
        names = {key: name for name, key in self.keys.items()}
        cases = {
            site: {
                "values": {names[key]: value for key, value in values.items()},
                "written": {names[key]: value for key, value in self.written[site].items()},
                "run": self.runs.get(site),
            }
            for site, values in self.answer.items()
        }
        done = [row for row in rows if row["status"] != "skipped"]
        return {
            "values": next(iter(cases.values()))["values"]
            if len(cases) == 1
            else {name: v for row in done for name, v in row["best"]["values"].items()},
            "cost": done[-1]["best"]["cost"],
            "trial": done[-1]["best"]["trial"],
            "cases": cases,
        }

    @property
    def keys(self) -> dict[str, str]:
        """The key of the project each parameter writes."""
        return {name: one.key for name, one in self.options.parameters.items()}

    def _phase(self, phase: PhaseOptions, last: bool) -> dict:
        """Play one phase, on all the sites together or on each one.

        Parameters
        ----------
        phase : PhaseOptions
            Phase to play. Set in `pipeline.calibrate._Play.phases`.
        last : bool
            True for the last phase to play. Set in `pipeline.calibrate._Play.phases`.

        Returns
        -------
        dict
            Row of the phase for the journal.
        """
        parts = _search_parts(self.options, phase, self.cases)
        note(f"phase {phase.name}: {', '.join(phase.parameters)} on {', '.join(phase.targets)}")
        with doing(self.stage.call, "prepare"):
            briefs, places, parameters, ranges = self._ready(phase)
        before = next(iter(self.found.values()))  # the same keys on every site
        fitted = sorted({*before, *(self.keys[name] for name in phase.parameters)})
        weights = {s: options_of(case.project).weight for s, case in self.cases.items()}
        groups = [
            Group(
                phase,
                sites[0] if len(parts) > 1 else None,
                {s: places[s] for s in sites},
                {s: briefs[s] for s in sites},
                _unknowns(self.options, phase, {s: parameters[s] for s in sites}, self.cases),
                {s: weights[s] for s in sites},
                ranges,
                fitted,
            )
            for sites in parts
        ]
        at_once = max(1, self.options.parallel // len(groups))
        keep = phase.keep or (self.options.keep if last else "none")
        results = self.stage.each_of(
            groups, lambda group: search_group(self.stage, group, at_once, keep, last)
        )
        for group in groups:
            for place in group.places.values():
                self.stage.workers.each(forget_case, place)
        rows = [row for _, row in results]
        self.runs = {site: run for row in rows for site, run in row["best"]["runs"].items()}
        for group, (result, _) in zip(groups, results, strict=True):
            for site in group.places:
                values = group.shared.on(site, result.values)
                values = {self.keys[name]: value for name, value in values.items()}
                self.written[site] |= self._write_found(phase, site, values)
                self.answer[site] |= values
                if phase.keep_fixed:
                    self.found[site] |= values
                    self.seen[site] |= {*briefs[site].windows}
        if len(rows) == 1:
            return rows[0] | {"fitted": fitted}
        whole = all(row["status"] == "completed" for row in rows)
        return {
            "name": phase.name,
            "status": "completed" if whole else "partial",
            "says": "",
            "best": {
                "values": {},
                "trial": None,
                "cost": float(np.mean([row["best"]["cost"] for row in rows])),
            },
            "sites": {group.site: row for group, row in zip(groups, rows, strict=True)},
            "fitted": fitted,
        }

    def _write_found(self, phase: PhaseOptions, site: str, values: Mapping[str, float]) -> dict:
        """Write the project of the phase with the values found, a file `hmp run` plays.

        Give the values as it writes them, in the unit of their keys.

        Parameters
        ----------
        phase : PhaseOptions
            Phase that found the values. Set in `pipeline.calibrate._Play.phases`.
        site : str
            Name of the site. Set in `pipeline.calibrate._Play._phase`.
        values : Mapping[str, float]
            Values found, by key of the project, in SI. Set in `pipeline.calibrate._Play._phase`.

        Returns
        -------
        dict
            Values as the project writes them, in the unit of their keys.
        """
        document = phase_document(self.cases[site].project, phase, self.found[site])
        name = phase.name if len(self.cases) == 1 else f"{phase.name}-{site}"
        path = self.journal.path / "found" / f"{name}.toml"
        path.parent.mkdir(exist_ok=True)
        atomic_write_text(path, project_text(project_of(with_values(document, values))))
        return {key: written_value(document, key, value) for key, value in values.items()}

    def _ready(self, phase: PhaseOptions) -> tuple[dict, dict, dict, dict]:
        """Prepare every site for a phase, and read the bounds of the parameters in SI.

        Parameters
        ----------
        phase : PhaseOptions
            Phase to prepare. Set in `pipeline.calibrate._Play.phases`.

        Returns
        -------
        briefs : dict
            Brief of each site.
        places : dict
            File of the prepared case of each site.
        parameters : dict
            Parameters of each site.
        ranges : dict
            Bounds in SI of the fixed ranges, by key.
        """
        folder = self.journal.path / ".hmp" / "phases" / phase.name
        keys = {name: self.keys[name] for name in phase.parameters}

        def one(site: str) -> tuple[Brief, dict[str, Parameter]]:
            """Prepare one site for the phase.

            Parameters
            ----------
            site : str
                Name of the site.

            Returns
            -------
            brief : Brief
                Brief of the prepared case.
            parameters : dict[str, Parameter]
                Parameters of the site.
            """
            document = phase_document(self.cases[site].project, phase, self.found[site])
            parameters = parameters_of(site, self.cases[site].project, phase, document, keys)
            with _about(site, self.cases):
                brief = self.stage.workers.call(
                    prepare_case,
                    folder / f"{site}.pkl",
                    document,
                    keys,
                    options_of(self.cases[site].project),
                    phase,
                    self.stage.call,
                    near=site,
                )
            for text in brief.warnings:
                warn(text)
            windows = sorted({*self.seen[site], *brief.windows})
            return dataclasses.replace(brief, windows=windows), parameters

        found = dict(zip(self.cases, self.stage.each_of(list(self.cases), one), strict=True))
        first = next(iter(self.cases))
        document = phase_document(self.cases[first].project, phase, self.found[first])
        ranges = {
            key: bounds_in_si(document, key, ends)
            for key, ends in self.options.fixed_range.items()
            if key not in keys.values()
        }
        rows = [{"site": site} | row for site, (brief, _) in found.items() for row in brief.sources]
        old = self.journal.document["sources"]
        self.journal.write(sources=old + [row for row in rows if row not in old])
        said = [f"{site}, {text}" for site, (brief, _) in found.items() for text in brief.doubts]
        self.doubts += [text for text in said if text not in self.doubts]
        return (
            {site: brief for site, (brief, _) in found.items()},
            {site: folder / f"{site}.pkl" for site in found},
            {site: parameters for site, (_, parameters) in found.items()},
            ranges,
        )


@contextmanager
def _about(site: str, cases: Mapping[str, SiteProject]) -> Iterator[None]:
    """Name the site in an error raised while it is prepared, when there are several.

    Parameters
    ----------
    site : str
        Name of the site.
    cases : Mapping[str, SiteProject]
        Project of each site by name.
    """
    try:
        yield
    except HmpError as error:
        if len(cases) > 1:
            error.message = f"{site}: {error.message}"
        raise


# %% the parameters of a phase
def parameters_of(
    site: str,
    project: ProjectBase,
    phase: PhaseOptions,
    document: Document,
    keys: Mapping[str, str],
) -> dict[str, Parameter]:
    """The parameters of a phase on a site, in SI. `document` is the project of the phase.

    Parameters
    ----------
    site : str
        Name of the site, read by the refusal.
    project : ProjectBase
        Project of the site.
    phase : PhaseOptions
        Phase of the calibration.
    document : Document
        Project of the phase, as tables. From `pipeline.trial.phase_document` or set in
        `pipeline.calibrate._check_every_phase`.
    keys : Mapping[str, str]
        Key of the project each parameter of the phase writes, by parameter name.

    Returns
    -------
    dict[str, Parameter]
        Parameters by name, bounds and start in SI.

    Raises
    ------
    ConfigError
        When a parameter has no bounds, or a phase widens them.
    """
    own = options_of(project).parameters
    out = {}
    for name, key in keys.items():
        bounds = phase.bounds.get(name) or own[name].bounds
        if bounds is None:
            raise ConfigError(
                f"[calibration.parameters.{name}] has no bounds on {site}, write bounds or the "
                f"columns {name}_min and {name}_max",
                code="E101",
            )
        low, high = bounds_in_si(document, key, bounds)
        if name in phase.bounds and own[name].bounds is not None:
            least, most = bounds_in_si(document, key, own[name].bounds)
            if low < least or high > most:
                raise ConfigError(
                    f"the phase {phase.name} looks for {name} between {low:g} and {high:g}, outside "
                    f"its bounds {least:g} and {most:g}: a phase narrows them",
                    code="E101",
                )
        start = own[name].start
        if start is not None:
            start = bounds_in_si(document, key, (start, start))[0]
        out[name] = Parameter(
            low,
            high,
            own[name].scale,
            own[name].prior,
            start,
            deviations=own[name].prior_deviations,
        )
    return out


def _unrecorded(rows: Iterable[Mapping[str, Any]]) -> dict[str, str]:
    """The runs that could not be made, with the reason.

    Parameters
    ----------
    rows : Iterable[Mapping[str, Any]]
        Rows of the phases played. Set in `pipeline.calibrate._Play.phases`.

    Returns
    -------
    dict[str, str]
        Reason of each run that could not be made, by run name.
    """
    played = [row for row in rows if row["status"] != "skipped"]
    each = [one for row in played for one in (row.get("sites") or {None: row}).values()]
    return {name: why for one in each for name, why in one["unrecorded"].items()}


# %% planning and promoting
def plan(
    project: ProjectBase,
    call: Call | None = None,
    *,
    sites: Mapping[str, SiteProject] | None = None,
    until: str | None = None,
    prepare: bool = True,
    **given: Any,
) -> list[dict]:
    """What a calibration would do, one row per phase and search, without a solve.

    Sites that share a parameter make one search, the others one each.

    With `prepare`, the site, the data, the mesh and the targets of every phase are made, so a
    missing record or a wrong bound is refused now. The values of a phase that is not played yet
    are the ones of the project.

    Parameters
    ----------
    project : ProjectBase
        Project with its `[calibration]`.
    call : Call | None, optional
        What the run may touch, the one of the project when None.
    sites : Mapping[str, SiteProject] | None, optional
        Projects of several sites by name, None for one site.
    until : str | None, optional
        Name of the last phase to plan, None for all of them.
    prepare : bool, optional
        True to make the site, the data, the mesh and the targets of every phase.
    **given : Any
        Keys of `[calibration]` that replace the written ones, None values ignored.

    Returns
    -------
    list[dict]
        One row per phase and search.
    """
    call = project.call(call)
    options, steps = asked_of(project, until, {k: v for k, v in given.items() if v is not None})
    cases = dict(sites) if sites else {project.site.name or "site": SiteProject(project)}
    _check_every_phase(options, steps, cases)
    rows = []
    folder = Path(call.root) / ".hmp" / "work"
    with Workers(1, call, partial(open_bench, memory=options.memory)) as workers:
        for phase in steps:
            for part in _search_parts(options, phase, cases):
                name, chosen = method_of(phase.method or options.method)
                keys = {one: options.parameters[one].key for one in phase.parameters}
                documents = {site: phase_document(cases[site].project, phase, {}) for site in part}
                parameters = {
                    site: parameters_of(site, cases[site].project, phase, document, keys)
                    for site, document in documents.items()
                }
                space = _unknowns(options, phase, parameters, cases).space
                signed = all(is_signed(options.targets[one]) for one in phase.targets)
                name = name or default_method(space, signed)
                row = {
                    "phase": phase.name,
                    "site": ", ".join(part),
                    "parameters": list(phase.parameters),
                    "keys": keys,
                    "targets": list(phase.targets),
                    "method": name,
                    "after": phase.after,
                }
                rows.append(row)
                if not prepare:
                    continue
                briefs = []
                for site, document in documents.items():
                    place = folder / f"plan-{phase.name}.pkl"
                    asked = options_of(cases[site].project)
                    with _about(site, cases):
                        briefs.append(
                            workers.call(prepare_case, place, document, keys, asked, phase, call)
                        )
                    place.unlink()
                seeking = Search(
                    space,
                    name,
                    max_trials=phase.max_trials or options.max_trials,
                    stopping=options.stopping,
                    **chosen,
                )
                starts = starts_of(options, phase, seeking.name)
                row |= {
                    "parameters": {n: [p.low, p.high] for n, p in space.parameters.items()},
                    "targets": {
                        target: sum(brief.sizes[target] for brief in briefs)
                        for target in briefs[0].sizes
                    },
                    "starts": starts,
                    "max_trials": starts * seeking.max_trials,
                    "cells": sum(brief.cells for brief in briefs),
                }
    return rows


def promote(
    session: Session,
    trial: int,
    *,
    phase: str | None = None,
    site: str | None = None,
    call: Call | None = None,
) -> Run:
    """Make a run of any trial of a session. It is solved, unless a run has the same solution.

    `phase` is the last one by default, and `site` has to be named when there are several.

    Parameters
    ----------
    session : Session
        Session that holds the trial.
    trial : int
        Number of the trial within its phase.
    phase : str | None, optional
        Name of the phase, the last one when None.
    site : str | None, optional
        Name of the site, needed when the session has several.
    call : Call | None, optional
        What the run may touch.

    Returns
    -------
    Run
        Run of the trial.

    Raises
    ------
    NotFoundError
        When the session has no such trial.
    UsageError
        When a site has to be named, or the phase did not end.
    """
    played = [row["name"] for row in session.document["phases"]]
    phase = phase or (played[-1] if played else None)
    line = next(
        (
            line
            for line in reversed(list(lines_of(session.path)))
            if (line["phase"], line["trial"]) == (phase, trial)
            and (site or "") in ("", *line["cases"])
        ),
        None,
    )
    if line is None:
        raise NotFoundError(f"{session.name} has no trial {trial} in {phase}", code="E002")
    sites = session.document["sites"]
    if site is None and len(sites) > 1:
        raise UsageError(f"the session has {len(sites)} sites, name one", code="E001")
    site = site or sites[0]
    values = {
        session.document["keys"][name]: value
        for name, value in line["cases"][site]["values"].items()
    }
    label = phase if len(sites) == 1 else f"{phase}-{site}"
    stem = stem_of(session.name) if len(sites) == 1 else f"{stem_of(session.name)}-{site}"
    found = session.path / "found" / f"{label}.toml"
    if not found.is_file():
        raise UsageError(
            f"the phase {phase} did not end, calibrate again and the session goes on", code="E001"
        )
    document = read(found)
    document = laid_over(with_values(document, values), set={"run.name": f"{stem}-t{trial:04d}"})
    project = project_of(document)
    call = project.call(call)
    prepared = prepare_model(prepare_inputs(project, call))
    about = {"session": session.name, "phase": phase, "trial": trial, "cost": line["cost"]}
    about["fitted"] = next(r["fitted"] for r in session.document["phases"] if r["name"] == phase)
    undelivered: list[Exception] = []
    done = record_solved(prepared, None, {"trial": about}, undelivered=undelivered)
    draw_run(project.figures, done, call)
    if undelivered:
        raise undelivered[0]
    return done


# %% what the report says
def double_uses(options: CalibrationOptions, sources: list[Mapping[str, Any]]) -> list[str]:
    """One sentence per measurement that the model reads and that a target compares it with.

    The score is then no proof: the model was given a part of the answer. Two uses are one when the
    files have the same content, whatever their names.

    Parameters
    ----------
    options : CalibrationOptions
        Calibration options, read for its targets.
    sources : list[Mapping[str, Any]]
        Files the session read, each with `file`, `sha256` and `use`.

    Returns
    -------
    list[str]
        One sentence per measurement used twice.
    """
    out = []
    for name, target in options.targets.items():
        if not isinstance(target.observed, str):
            continue
        section = f"[{'.'.join(target.observed.split('.')[:2])}]"
        read = {row["sha256"]: row["file"] for row in sources if row["use"] == section}
        for row in sources:
            if row["sha256"] in read and row["use"] != section:
                out.append(
                    f"{Path(read[row['sha256']]).name} is what the target {name} compares the model "
                    f"with and what {row['use']} gives to the model: a good fit there does not show "
                    "that the model is right"
                )
    return list(dict.fromkeys(out))


def moved_recharge(
    lines: Iterable[Mapping[str, Any]], tolerance: float = ReportNumbers().recharge_tolerance
) -> list[str]:
    """A sentence for each phase whose streams were compared under several recharges.

    Where the streams start depends on K / R alone, so the K of such a phase holds for the recharge
    of its trial and for no other.

    Parameters
    ----------
    lines : Iterable[Mapping[str, Any]]
        Lines of the trials in the journal, from `calibration.journal.lines_of`.
    tolerance : float, optional
        Relative change of the mean recharge under which two trials count as the same, from
        `[calibration.report]`.

    Returns
    -------
    list[str]
        One sentence per phase and site with several recharges.
    """
    seen: dict[tuple[str, str], list[float]] = {}
    for line in lines:
        for site, case in line["cases"].items():
            for part, value in (case["parts"] or {}).items():
                if part.endswith(f".{MEAN_RECHARGE}"):
                    seen.setdefault((line["phase"], site), []).append(value)
    return [
        f"the mean recharge went from {min(rates):.4g} to {max(rates):.4g} m/s between the trials "
        f"of {phase} at {site}, and the streams tell the ratio K / R: read the K found with the "
        "recharge of its trial"
        for (phase, site), rates in seen.items()
        if max(rates) - min(rates) > tolerance * max(rates)
    ]


def lines_of_the_answers(
    rows: Iterable[Mapping[str, Any]], lines: Iterable[Mapping[str, Any]]
) -> Iterator[tuple[Mapping[str, Any], Mapping[str, Any]]]:
    """What each search found, with the line its best trial has in the journal.

    Parameters
    ----------
    rows : Iterable[Mapping[str, Any]]
        Rows of the phases played. Set in `pipeline.calibrate._Play.phases`.
    lines : Iterable[Mapping[str, Any]]
        Lines of the trials in the journal, from `calibration.journal.lines_of`.

    Yields
    ------
    searched : Mapping[str, Any]
        Row of the search.
    line : Mapping[str, Any]
        Line of its best trial.
    """
    searches = {
        (row["name"], site): one
        for row in rows
        if row["status"] != "skipped"
        for site, one in (row.get("sites") or {None: row}).items()
    }
    for line in lines:
        searched = searches.get((line["phase"], line["site"]))
        if searched and line["trial"] is not None and searched["best"]["trial"] == line["trial"]:
            yield searched, line


def far_streams(rows: Iterable[Mapping[str, Any]], lines: Iterable[Mapping[str, Any]]) -> list[str]:
    """A sentence for each answer whose streams lie further from the map than the map can tell.

    The rule is the Eq. 4 of Abherve et al. (2023), read at the answer alone: a trial on the way
    there may be anywhere.

    Parameters
    ----------
    rows : Iterable[Mapping[str, Any]]
        Rows of the phases played. Set in `pipeline.calibrate._Play.phases`.
    lines : Iterable[Mapping[str, Any]]
        Lines of the trials in the journal, from `calibration.journal.lines_of`.

    Returns
    -------
    list[str]
        One sentence per answer, phase, site and network too far from the map.
    """
    out = {}
    for _, line in lines_of_the_answers(rows, lines):
        for site, case in line["cases"].items():
            parts = case["parts"] or {}
            for name in [part.removesuffix(".D_optim") for part in parts if ".D_optim" in part]:
                apart, told = parts[f"{name}.D_optim"], parts[f"{name}.validity_length_m"]
                if apart is not None and apart > told:
                    out[line["phase"], site, name] = (
                        f"at the answer of {line['phase']} at {site}, the streams of {name} lie "
                        f"{apart:.0f} m from the mapped ones, more than the {told:.0f} m the map "
                        "can tell: the value may hold for a network that is not the real one"
                    )
    return list(out.values())


def two_answers(rows: Iterable[Mapping[str, Any]], numbers: ReportNumbers) -> list[str]:
    """A sentence for each search whose starts ended as good as each other at other values.

    Parameters
    ----------
    rows : Iterable[Mapping[str, Any]]
        Rows of the phases played. Set in `pipeline.calibrate._Play.phases`.
    numbers : ReportNumbers
        What counts as good and as another answer, from `[calibration.report]`.

    Returns
    -------
    list[str]
        One sentence per phase, or per site of a phase searched site by site.
    """
    out = []
    for phase in rows:
        for site, row in (phase.get("sites") or {None: phase}).items():
            if not row.get("starts"):
                continue
            space = Space({name: Parameter(**one) for name, one in row["parameters"].items()})
            if far_apart(space, row["starts"], numbers.good_cost_share, numbers.apart_share):
                where = phase["name"] if site is None else f"{phase['name']} at {site}"
                out.append(
                    f"two starts of {where} ended as good as each other at other values: the "
                    "measurements do not choose between them, so give both, or add a target that "
                    "tells them apart"
                )
    return out


def lost_dates(rows: Iterable[Mapping[str, Any]], lines: Iterable[Mapping[str, Any]]) -> list[str]:
    """A sentence for each answer whose cost leaves observations out, for want of a model value.

    Parameters
    ----------
    rows : Iterable[Mapping[str, Any]]
        Rows of the phases played. Set in `pipeline.calibrate._Play.phases`.
    lines : Iterable[Mapping[str, Any]]
        Lines of the trials in the journal, from `calibration.journal.lines_of`.

    Returns
    -------
    list[str]
        One sentence per answer and target with observations left out.
    """
    out = []
    for searched, line in lines_of_the_answers(rows, lines):
        for site, case in line["cases"].items():
            for name, size in searched["targets"][site].items():
                kept = (case["sizes"] or {}).get(name, size)
                if kept < size:
                    out.append(
                        f"at the answer of {line['phase']} at {site}, the model gives a value for "
                        f"{kept} of the {size} observations of {name}, the others fall on a dry cell "
                        "and the cost leaves them out: read it with care, or refuse such a trial "
                        f"with [calibration.targets.{name}] min_samples"
                    )
    return out


def _write_report(journal: Journal) -> None:
    """report.md, from what session.json says.

    Parameters
    ----------
    journal : Journal
        Journal of the session.
    """
    atomic_write_text(journal.path / "report.md", report_of(journal.document))
