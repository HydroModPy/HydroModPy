"""One search of a calibration: a method, a group of sites, their trials and the runs to keep.

`search_group` is the bridge between a method, which knows points and costs, and the solves of
`pipeline/trial.py`, which know a catchment. A trial is played on every site of the group, side by
side in the processes, and its cost is the weighted mean of theirs. Every solve is written in the
journal when it ends, so a crash loses the ones that were running and nothing else.

After the search the best trials become runs, then a few more solves around the answer say how far
each value can be trusted (`calibration/uncertainty.py`).
"""

from __future__ import annotations

import dataclasses
import math
import re
import threading
import time
from collections.abc import Callable, Mapping
from concurrent.futures import FIRST_EXCEPTION, ThreadPoolExecutor, wait
from contextvars import copy_context
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any

import numpy as np

from hydromodpy.calibration.journal import Journal, Mark, case_line, line_of, mark_of
from hydromodpy.calibration.method import Score, Trial, what_failed
from hydromodpy.calibration.methods import method_named
from hydromodpy.calibration.options import (
    CalibrationOptions,
    PhaseOptions,
    ReportNumbers,
    method_of,
)
from hydromodpy.calibration.parameters import Space
from hydromodpy.calibration.search import Result, Search, drive
from hydromodpy.calibration.sharing import Shared
from hydromodpy.calibration.starts import endings, good_ranges, renumbered, spread, together
from hydromodpy.calibration.uncertainty import Misfit, Signed, linearised, steps
from hydromodpy.calibration.workers import Workers
from hydromodpy.call import Call, Clock
from hydromodpy.errors import CalibrationError
from hydromodpy.events import count, doing, note, warn
from hydromodpy.io import sha256_value
from hydromodpy.pipeline.run import after_its_twin
from hydromodpy.pipeline.trial import Brief, Played, play_trial, record_trial
from hydromodpy.runs.folder import stem_of
from hydromodpy.scoring import MetricNumbers


@dataclass(frozen=True)
class Group:
    """The sites of one search, and what it needs to play a trial on each.

    Parameters
    ----------
    phase : PhaseOptions
        Options of the phase, from `[calibration]`.
    site : str | None
        Name of the site of a search of its own, None when the sites are searched together.
    places : dict[str, Path]
        Folder of each site, by name.
    briefs : dict[str, Brief]
        What the session knows of the ready case of each site, from `pipeline.trial.prepare_case`.
    shared : Shared
        Unknowns of the search and what each one is on a site.
    weights : dict[str, float]
        Weight of each site in the cost.
    ranges : dict[str, tuple[float, float]]
        Plausible range (low, high) in SI of each key that is not fitted.
    fitted : list[str]
        Keys found by this phase and by the ones it starts from.
    """

    phase: PhaseOptions
    site: str | None  # the one of a search of its own, None when they are searched together
    places: dict[str, Path]
    briefs: dict[str, Brief]
    shared: Shared
    weights: dict[str, float]  # of each site in the cost
    ranges: dict[str, tuple[float, float]]  # key that is not fitted -> its plausible range, SI
    fitted: list[str]  # the keys found by this phase and by the ones it starts from

    @property
    def label(self) -> str:
        """The phase, and its site when each one has its search."""
        return self.phase.name if self.site is None else f"{self.phase.name}-{self.site}"

    def score_of(self, scores: Mapping[str, Score]) -> Score:
        """The score of a trial: the weighted mean over the sites.

        Parameters
        ----------
        scores : Mapping[str, Score]
            Score of the trial on each site, by name.

        Returns
        -------
        Score
            Score whose cost is the weighted mean over the sites.
        """
        if len(scores) == 1:
            return next(iter(scores.values()))
        total = sum(self.weights.values())
        cost = sum(self.weights[s] * one.cost for s, one in scores.items()) / total
        signed = None
        if all(one.signed is not None for one in scores.values()):
            signed = sum(self.weights[s] * one.signed for s, one in scores.items()) / total
        likelihoods = [one.log_likelihood for one in scores.values()]
        return Score(
            cost,
            signed,
            {site: one.cost for site, one in scores.items()},
            {},
            None if None in likelihoods else sum(likelihoods),
        )


@dataclass
class Stage:
    """What the searches of a session share.

    Parameters
    ----------
    journal : Journal
        Journal of the session, from `calibration.journal.open_journal`.
    call : Call
        Bounds of the session.
    options : CalibrationOptions
        Options of the calibration, from `[calibration]`.
    sites : tuple[str, ...]
        Names of the sites of the session.
    workers : Workers
        Processes that solve the trials, from `calibration.workers.Workers`.
    clock : Clock
        Clock that sums the times of the trials.
    on_trial : Callable[[dict], None] | None, optional
        Function that receives a record of each ended trial, None to receive none.
    lock : threading.Lock, optional
        Lock shared by the threads of the searches.
    said : set[str], optional
        Warnings the trials have already told, without their numbers.
    """

    journal: Journal
    call: Call
    options: CalibrationOptions
    sites: tuple[str, ...]
    workers: Workers
    clock: Clock
    on_trial: Callable[[dict], None] | None = None
    lock: threading.Lock = field(default_factory=threading.Lock)
    said: set[str] = field(default_factory=set)

    def each_of(
        self, items: list, function: Callable[[Any], Any], at_once: int | None = None
    ) -> list:
        """The function on every item, side by side in threads: the processes do the work.

        The first error ends the others too, and is raised once nothing runs any more: a site that
        went on would write in a session that is over.

        Parameters
        ----------
        items : list
            Items the function is applied to.
        function : Callable[[Any], Any]
            Function of one item, run in a thread when there are several items.
        at_once : int | None, optional
            Most threads, None for `parallel` of [calibration].

        Returns
        -------
        list
            Results in the order of the items.
        """
        if len(items) == 1:
            return [function(items[0])]
        threads = ThreadPoolExecutor(at_once or self.options.parallel)
        # the context goes with it: what a thread says goes to the step that is open here
        futures = [threads.submit(copy_context().run, function, item) for item in items]
        try:
            for future in wait(futures, return_when=FIRST_EXCEPTION).done:
                future.result()
            return [future.result() for future in futures]
        except BaseException:
            self.workers.give_up()
            raise
        finally:
            threads.shutdown(wait=True, cancel_futures=True)

    def play_one(
        self,
        place: Path,
        values: Mapping[str, float],
        worth: set[Mark] | None = None,
        changes: Mapping[str, float] | None = None,
    ) -> Score:
        """The score of one solve on one site, in a free process.

        Parameters
        ----------
        place : Path
            Folder of the site.
        values : Mapping[str, float]
            Value of each parameter of the trial on this site.
        worth : set[Mark] | None, optional
            Marks of the trials whose flow is still worth keeping, None to keep no flow.
        changes : Mapping[str, float] | None, optional
            SI values of other keys of the project, to see what a fixed parameter moves.

        Returns
        -------
        Score
            Score of the solve.
        """
        limit_s = self.options.trial_limit
        played: Played = self.workers.call(
            play_trial, place, values, worth, limit_s, changes, near=place, limit_s=limit_s
        )
        with self.lock:
            self.clock.merge(Clock(totals=played.clock))
            # the same words with the numbers of another trial teach nothing more
            shapes = {
                re.sub(r"(?<![\w.])-?\d[\d.]*(e[-+]?\d+)?", "#", t): t for t in played.warnings
            }
            fresh = [text for shape, text in shapes.items() if shape not in self.said]
            self.said |= shapes.keys()
        for text in fresh:
            warn(text)
        return played.score


def starts_of(options: CalibrationOptions, phase: PhaseOptions, method: str) -> int:
    """The number of starts of a phase, one when its method has no start.

    Parameters
    ----------
    options : CalibrationOptions
        Options of the calibration.
    phase : PhaseOptions
        Phase to play.
    method : str
        Name of the method of the phase.

    Returns
    -------
    int
        Number of searches to play.

    Raises
    ------
    CalibrationError
        When `starts` is asked for this method alone, which ends at the same place each time.
    """
    asked = phase.starts or options.starts
    if asked == 1 or method_named(method)[1].walks:
        return asked
    if phase.starts or not options.phases:
        raise CalibrationError(
            f"starts = {asked} plays the search again from elsewhere, and {method} has no "
            "start: take starts out, or use a method that walks down the cost such as "
            "scipy_nelder_mead or cma_es",
            code="E602",
        )
    return 1


def refuse_no_sign(method: str, phase: PhaseOptions, signed: bool) -> None:
    """Refuse a method that follows the sign of the misfit when the targets give none.

    Parameters
    ----------
    method : str
        Name of the method of the phase.
    phase : PhaseOptions
        Phase to play.
    signed : bool
        True when every target of the phase gives a signed misfit.

    Raises
    ------
    CalibrationError
        When the method needs a sign and a target has none.
    """
    if method_named(method)[1].signed and not signed:
        raise CalibrationError(
            f"{method} follows a misfit that has a sign, which the targets of {phase.name} do not "
            "give: use the metric distance_gap or mean_gap, or another method",
            code="E602",
        )


def search_group(
    stage: Stage, group: Group, at_once: int, keep: str | int, last: bool
) -> tuple[Result, dict]:
    """Look for the values of a group of sites, keep its best trials as runs, and say how sure.

    Parameters
    ----------
    stage : Stage
        What the searches of the session share.
    group : Group
        Sites of this search. Set in `pipeline.calibrate._Play._phase`.
    at_once : int
        Number of trials of this search played at once. Set in `pipeline.calibrate._Play._phase`.
    keep : str | int
        Trials to make runs of, "best", "none", "all" or a number. Set in
        `pipeline.calibrate._Play._phase`.
    last : bool
        True for the last phase, whose run names leave out the phase. Set in
        `pipeline.calibrate._Play.phases`.

    Returns
    -------
    result : Result
        Result of the search.
    row : dict
        Record of the phase, with its best trial, its runs and its uncertainty.

    Raises
    ------
    CalibrationError
        When the method needs a signed misfit that the targets do not give.
    """
    phase, trials = group.phase, Trials(stage, group, keep)
    name, options = method_of(phase.method or stage.options.method)
    space = group.shared.space
    signed = all(brief.signed for brief in group.briefs.values())
    asked = phase.max_trials or stage.options.max_trials

    def seeking_in(space: Space, seed: int, at_once: int) -> Search:
        """One search of the phase.

        Parameters
        ----------
        space : Space
            Parameters of the search, with its start.
        seed : int
            Seed of its draws.
        at_once : int
            Number of its trials played at once.

        Returns
        -------
        Search
            Search ready to be played.
        """
        return Search(
            space,
            name,
            max_trials=asked,
            seed=seed,
            parallel=at_once,
            known=trials.known,
            signed=signed,
            stopping=stage.options.stopping,
            **options,
        )

    seeking = seeking_in(space, stage.options.seed, at_once)
    refuse_no_sign(seeking.name, phase, signed)
    starts = starts_of(stage.options, phase, seeking.name)
    if starts < stage.options.starts and phase.starts is None:
        note(f"phase {phase.name} plays its search once, {seeking.name} has no start")
    budget, spaces = seeking.max_trials, spread(space, starts, stage.options.seed)
    side_by_side = min(starts, at_once)
    if starts > 1:
        # each search numbers its trials after the ones the searches before it may play
        searches = {
            k * budget: seeking_in(one, stage.options.seed + k, at_once // side_by_side)
            for k, one in enumerate(spaces)
        }
    else:
        searches = {0: seeking}
    lowest, played, telling = math.inf, 0, threading.Lock()
    lost: dict[int, str] = {}  # the searches without an answer, and why

    def ended(trial: Trial) -> None:
        """Record an ended trial, count it and note a new lowest cost.

        Parameters
        ----------
        trial : Trial
            Trial that ended, with its number in the phase.
        """
        nonlocal lowest, played
        trials.ended(trial)
        with telling:
            played += 1
            count(played, starts * budget, f"{played} of {starts * budget} trials")
            if not trial.failed and trial.cost < lowest:
                lowest = trial.cost
                values = ", ".join(f"{name} {value:.3g}" for name, value in trial.values.items())
                note(f"trial {trial.number}, cost {lowest:.4g}, {values}")

    def search_from(before: int) -> Result | None:
        """Play one of the searches to its end.

        Parameters
        ----------
        before : int
            Most trials of the searches before it, which its numbers follow.

        Returns
        -------
        Result | None
            Its result, None when none of its trials gave a score and there are other starts.
        """
        try:
            return drive(
                searches[before],
                lambda trial: trials.play(renumbered(trial, before)),
                stage.call,
                lambda trial: ended(renumbered(trial, before)),
                stage.workers.give_up,
            )
        except CalibrationError as error:
            if starts == 1 or not searches[before].done:
                raise
            lost[before] = error.message
            return None

    where = "" if group.site is None else f"{group.site} "
    with doing(stage.call, f"{where}search"):
        ends = stage.each_of(list(searches), search_from, side_by_side)
        found = {before: one for before, one in zip(searches, ends, strict=True) if one}
        if not found:
            raise CalibrationError(
                f"none of the {starts} starts gave a score: {lost[0]}", code="E600"
            )
        result = together(space, found, stage.options.seed)
    with doing(stage.call, f"{where}runs"):
        runs, unrecorded = trials.record(result, last)
        note(", ".join(runs.values()) or "none kept")
    sure = None
    if stage.options.uncertainty:
        with doing(stage.call, f"{where}uncertainty"):
            sure = widths_of(stage, group, result)
    return result, {
        "name": phase.name,
        "status": "completed" if result.settled else "partial",
        "says": result.answer.says,
        "method": result.method,
        "options": seeking.options.model_dump(mode="json"),
        "seed": result.seed,
        "parallel": at_once,
        "max_trials": starts * budget,
        "trials": len(result.trials),
        "failed": {t.number: t.error for t in result.trials if t.failed},
        "parameters": {
            n: {"low": p.low, "high": p.high, "scale": p.scale} for n, p in space.parameters.items()
        },
        "targets": {s: brief.sizes for s, brief in group.briefs.items()},
        "best": {
            "trial": result.best.number,
            "cost": result.best.cost,
            "parts": result.best.score.parts,
            "values": result.values,
            "at_bounds": at_bounds(result, stage.options.report.at_bound_share),
            "cases": {s: group.shared.on(s, result.values) for s in group.places},
            "runs": runs,
        },
        "unrecorded": unrecorded,
        "starts": endings(spaces, found, lost, budget) if starts > 1 else None,
        "good": good_ranges(result, stage.options.report.good_cost_share),
        "laws": group.shared.laws(result.values),
        "uncertainty": sure,
        "sample": sample_of(result, stage.options.report.kept_draws),
    }


def sample_of(
    result: Result, kept: int = ReportNumbers().kept_draws
) -> list[dict[str, float]] | None:
    """The posterior sample of a phase in SI, at most `kept` even draws, None for a point.

    Parameters
    ----------
    result : Result
        Result of the search, from `calibration.search.drive`.
    kept : int, optional
        Number of draws kept at most, evenly spaced. From `ReportNumbers.kept_draws`.

    Returns
    -------
    list[dict[str, float]] | None
        Values in SI of each kept draw, None when the answer is a point.
    """
    points = result.answer.sample
    if points is None:
        return None
    even = np.unique(np.linspace(0, len(points) - 1, min(len(points), kept)).astype(int))
    return [result.space.values(points[i]) for i in even]


def at_bounds(result: Result, share: float = ReportNumbers().at_bound_share) -> list[str]:
    """The parameters whose value ended within `share` of its range from one of its bounds.

    Parameters
    ----------
    result : Result
        Result of the search, from `calibration.search.drive`.
    share : float, optional
        Share of the range within which a value counts as at a bound.

    Returns
    -------
    list[str]
        Names of the parameters that ended at a bound.
    """
    space = result.space
    point = space.point(result.values)
    gap = np.minimum(point - space.low, space.high - point) / space.width
    return [name for name, one in zip(space.names, gap, strict=True) if one <= share]


def series_of(
    stage: Stage,
    group: Group,
    site: str,
    values: Mapping[str, float],
    score: Score,
    changes: Mapping[str, float] | None = None,
) -> str | None:
    """The file of the simulated values of a site at these values, written once.

    Its name holds the key of the case too: the same values on other data give other series.

    Parameters
    ----------
    stage : Stage
        What the searches of the session share.
    group : Group
        Sites of this search.
    site : str
        Name of the site, a key of `Group.places`, from `pipeline.calibrate._Play._phase`.
    values : Mapping[str, float]
        Value of each parameter on this site. From `Shared.on` or set in
        `pipeline.search.Trials._write`.
    score : Score
        Score of the solve, which holds the simulated values. Set in `pipeline.search.Trials._write`
        or `pipeline.search._solved`.
    changes : Mapping[str, float] | None, optional
        SI values of other keys of the project, None when none moved.

    Returns
    -------
    str | None
        Path of the file relative to the journal folder, None when the score holds no simulated
        value.
    """
    brief = group.briefs[site]
    digest = sha256_value([brief.key, mark_of({**values, **(changes or {})})])
    name = f"{group.phase.name}-{site}-{digest[:12]}"
    file = f"series/{name}.parquet"
    if (stage.journal.path / file).is_file():
        return file
    return stage.journal.add_series(name, brief.observed, score)


# -- the trials of a search -------------------------------------------------------------------------


class Trials:
    """The trials of one search: play them, remember them, keep the best ones."""

    def __init__(self, stage: Stage, group: Group, keep: str | int) -> None:
        """Prepare the trials of one search.

        Parameters
        ----------
        stage : Stage
            What the searches of the session share.
        group : Group
            Sites of this search.
        keep : str | int
            Trials to make runs of, "best", "none", "all" or a number.
        """
        self.session, self.group, self.keep = stage, group, keep
        self.wanted = {"best": 1, "none": 0, "all": math.inf}.get(keep, keep)
        self.scores: dict[Mark, dict[str, Score]] = {}  # of each point, by site
        self.costs: dict[Mark, float] = {}
        self.written: dict[Mark, set[int | None]] = {}

    def known(self, values: Mapping[str, float]) -> Score | None:
        """The score of a point a former trial solved on every site.

        Parameters
        ----------
        values : Mapping[str, float]
            Value of each parameter of the point.

        Returns
        -------
        Score | None
            Score of the point, None when a site has no former solve of it.
        """
        scores = {}
        for site, brief in self.group.briefs.items():
            one = self.session.journal.known(brief.key, self.group.shared.on(site, values))
            if one is None:
                return None
            scores[site] = one
        self.scores[mark_of(values)] = scores
        return self._told(values, scores)

    def _told(self, values: Mapping[str, float], scores: dict[str, Score]) -> Score:
        """Keep the cost of a point and give its score.

        Parameters
        ----------
        values : Mapping[str, float]
            Value of each parameter of the point.
        scores : dict[str, Score]
            Score of the point on each site, by name. Set in `pipeline.search.Trials.known` or
            `pipeline.search.Trials.play`.

        Returns
        -------
        Score
            Score of the point over the sites.
        """
        score = self.group.score_of(scores)
        with self.session.lock:
            self.costs[mark_of(values)] = score.cost
        return score

    def _worth(self) -> list[dict[str, float]]:
        """The points whose flow may still become a run: the best ones so far.

        Returns
        -------
        list[dict[str, float]]
            Values of the points with the lowest costs, as many as the runs to keep.
        """
        with self.session.lock:
            ranked = sorted(self.costs, key=self.costs.get)
        return [dict(mark) for mark in ranked[: None if self.wanted == math.inf else self.wanted]]

    def play(self, trial: Trial) -> Score:
        """Play a trial on every site of the group, and write its line.

        Parameters
        ----------
        trial : Trial
            Trial to play, from `calibration.search.Search.ask`.

        Returns
        -------
        Score
            Score of the trial over the sites.

        Raises
        ------
        CalibrationError
            When a site fails and the search has several sites. With one site its own error is
            raised.
        """
        started = time.perf_counter()
        sites = list(self.group.places)
        worth = self._worth() if self.wanted else None
        on = {site: self.group.shared.on(site, trial.values) for site in sites}
        outcome: dict[str, Score | Exception] = {}

        def one(site: str) -> None:
            """Play the trial on one site, unless the journal already knows it.

            Parameters
            ----------
            site : str
                Name of the site.
            """
            marks = (
                None if worth is None else {mark_of(self.group.shared.on(site, v)) for v in worth}
            )
            key = self.group.briefs[site].key
            found = self.session.journal.known(key, on[site])
            if found is None:
                try:
                    found = self.session.play_one(self.group.places[site], on[site], marks)
                except Exception as error:  # noqa: BLE001 - the line says which site failed
                    found = error
            outcome[site] = found

        self.session.each_of(sites, one)
        trial = dataclasses.replace(trial, seconds=time.perf_counter() - started)
        errors = {site: e for site, e in outcome.items() if isinstance(e, Exception)}
        if errors:
            self._write(trial, None, outcome)
            site, error = next(iter(errors.items()))
            if len(sites) == 1:
                raise error
            raise CalibrationError(f"on {site}: {what_failed(error)}", code="E600") from error
        self.scores[mark_of(trial.values)] = outcome
        score = self._told(trial.values, outcome)
        self._write(trial, score, outcome)
        return score

    def ended(self, trial: Trial) -> None:
        """Write the line of a trial that was read back, or solved before it was asked.

        Parameters
        ----------
        trial : Trial
            Trial that ended.
        """
        mark = mark_of(trial.values)
        outcome = self.scores.get(mark)
        numbers = self.written.get(mark, set())
        written = self.session.journal.holds(self.group.phase.name, self.group.site, trial)
        if trial.number not in numbers and outcome is not None and not written:
            self._write(trial, trial.score, outcome)
        if self.session.on_trial is not None:
            self.session.on_trial(
                {
                    "phase": self.group.phase.name,
                    "site": self.group.site,
                    "trial": trial.number,
                    "values": trial.values,
                    "cost": None if trial.failed else trial.cost,
                    "error": trial.error,
                    "seconds": trial.seconds,
                    "known": trial.known,
                }
            )

    def _write(self, trial: Trial, score: Score | None, outcome: Mapping[str, Any]) -> None:
        """Write the line of a trial in the journal.

        Parameters
        ----------
        trial : Trial
            Trial to write.
        score : Score | None
            Score over the sites, None when a site failed. From `Trial.score` or
            `pipeline.search.Trials._told`.
        outcome : Mapping[str, Any]
            Score or error of each site, by name. Set in `pipeline.search.Trials.ended` or
            `pipeline.search.Trials.play`.
        """
        journal, group = self.session.journal, self.group
        number = trial.number or None  # a point solved before the method asked it has none yet
        mark = mark_of(trial.values)
        lines = {}
        for site, one in outcome.items():
            values = group.shared.on(site, trial.values)
            failed = isinstance(one, Exception)
            lines[site] = case_line(
                group.briefs[site].key,
                values,
                None if failed else one,
                series=None if failed else series_of(self.session, group, site, values, one),
                error=what_failed(one) if failed else None,
            )
        error = next((what_failed(o) for o in outcome.values() if isinstance(o, Exception)), None)
        journal.add(
            line_of(
                group.phase.name,
                group.site,
                number,
                trial.values,
                score,
                lines,
                error=error,
                seconds=trial.seconds,
                known=trial.known,
                why=None if number else "solved ahead",
            )
        )
        self.written.setdefault(mark, set()).add(number)

    # -- the runs kept ----------------------------------------------------------------------------

    def record(self, result: Result, last: bool) -> tuple[dict[str, str], dict[str, str]]:
        """Make runs of the trials to keep. Give the run of the answer on each site.

        A run that cannot be made, because its transport fails for instance, does not take the
        values found with it. The second table says why, by the name the run would have.

        Parameters
        ----------
        result : Result
            Result of the search, from `calibration.search.drive`.
        last : bool
            True for the last phase, whose run names leave out the phase.

        Returns
        -------
        runs : dict[str, str]
            Run of the answer on each site, by site.
        unrecorded : dict[str, str]
            Why a run could not be made, by the name it would have had.
        """
        if not self.wanted or not all(b.solves for b in self.group.briefs.values()):
            return {}, {}
        ranked = sorted(
            (t for t in result.trials if not t.failed), key=lambda t: (t.cost, t.number)
        )
        ranked = [t for t in ranked if not t.known or mark_of(t.values) in self.scores]
        distinct: dict[Mark, Trial] = {mark_of(result.best.values): result.best}
        for trial in ranked:
            distinct.setdefault(mark_of(trial.values), trial)
        kept = list(distinct.values())
        kept = kept if self.wanted == math.inf else kept[: self.wanted]
        answers: dict[str, str] = {}
        lost: dict[str, str] = {}
        for trial in kept:
            best = trial is result.best
            for site, place in self.group.places.items():
                name = self._run_name(site, None if best else trial.number, last)
                try:
                    done = self._recorded(result, trial, site, place, name, best)
                except Exception as error:  # noqa: BLE001 - it is said, and tried again next time
                    lost[name] = what_failed(error)
                    continue
                what = "the answer" if best else f"trial {trial.number}"
                where = f" on {site}" if len(self.session.sites) > 1 else ""
                self.session.journal.keep_run(
                    done, f"{what} of the phase {self.group.phase.name}{where}"
                )
                if best:
                    answers[site] = done
        return answers, lost

    def _run_name(self, site: str, number: int | None, last: bool) -> str:
        """Build the name of the run of a trial.

        Parameters
        ----------
        site : str
            Name of the site, part of the name when the session has several sites, from
            `pipeline.calibrate._Play._phase`.
        number : int | None
            Number of the trial, None for the answer. Set in `pipeline.search.Trials.record`.
        last : bool
            True for the last phase, which leaves the phase out of the name.

        Returns
        -------
        str
            Name of the run.
        """
        parts = [stem_of(self.session.journal.path.name)]
        if len(self.session.sites) > 1:
            parts.append(site)
        if not last:
            parts.append(self.group.phase.name)
        if number is not None:
            parts.append(f"t{number:04d}")
        return "-".join(parts)

    def _recorded(
        self, result: Result, trial: Trial, site: str, place: Path, name: str, best: bool
    ) -> str:
        """Make the run of a kept trial on one site.

        Parameters
        ----------
        result : Result
            Result of the search, from `calibration.search.drive`.
        trial : Trial
            Trial to keep. Set in `pipeline.search.Trials.record`.
        site : str
            Name of the site, a key of `Group.places`, from `pipeline.calibrate._Play._phase`.
        place : Path
            Folder of the site, a value of `Group.places`, from `pipeline.calibrate._Play._phase`.
        name : str
            Name of the run. From `pipeline.search.Trials._run_name`.
        best : bool
            True for the answer of the search, whose facts go under `calibration`. Set in
            `pipeline.search.Trials.record`.

        Returns
        -------
        str
            Name of the run made.
        """
        phase, session = self.group.phase, self.session
        about = {
            "session": session.journal.path.name,
            "phase": phase.name,
            "trial": trial.number,
            "cost": trial.cost,
            "fitted": self.group.fitted,
        }
        if best:
            facts = {
                "calibration": about
                | {
                    "status": "completed" if result.settled else "partial",
                    "windows": self.group.briefs[site].windows,
                    "at_bounds": at_bounds(result, session.options.report.at_bound_share),
                }
            }
        else:
            facts = {"trial": about}
        values = self.group.shared.on(site, trial.values)
        score = self.scores[mark_of(trial.values)][site]
        workers = session.workers
        again = partial(record_trial, solve_again=True)

        def recorded() -> str:
            """The run made from a flow a process kept, else from a new solve.

            Returns
            -------
            str
                Name of the run made.
            """
            done = [n for n in workers.each(record_trial, place, values, name, facts, score) if n]
            return (
                done[0]
                if done
                else workers.call(again, place, values, name, facts, score, near=place)
            )

        return after_its_twin(recorded, session.call)


# -- how sure ---------------------------------------------------------------------------------------


def widths_of(stage: Stage, group: Group, result: Result) -> dict:
    """How far each value can be trusted, from a few more solves around the answer.

    One solve moves each parameter by a step, and two take each parameter of `fixed_range` at the
    ends of its range. Each solve is written in the journal, so a session that goes on finds it.

    Parameters
    ----------
    stage : Stage
        What the searches of the session share.
    group : Group
        Sites of this search. Set in `pipeline.calibrate._Play._phase`.
    result : Result
        Result of the search, from `calibration.search.drive`.

    Returns
    -------
    dict
        Widths of the values, the parameters that move together, the shifts and the sentences that
        say them.
    """
    space = result.space
    point = space.point(result.values)
    rows = [(site, name) for site in group.places for name in group.briefs[site].compared]
    maps = [name for name in group.phase.targets if stage.options.targets[name].kind == "network"]
    step = steps(space, point, network=bool(maps), numbers=stage.options.widths)
    ranges = group.ranges
    asked = [
        (f"{name} moved", space.values(point + step * unit), None)
        for name, unit in zip(space.names, np.eye(space.size), strict=True)
    ]
    asked += [
        (f"{key} at its {end} end", result.values, {key: value})
        for key, ends in ranges.items()
        for end, value in zip(("low", "high"), ends, strict=True)
    ]
    solved = stage.each_of(
        [("the answer", result.values, None), *asked], lambda one: _solved(stage, group, *one)
    )
    if solved[0] is None:
        return _no_width("the solve with the answer failed")
    lost = [why for (why, _, _), one in zip(asked, solved[1:], strict=True) if one is None]
    moved = 1 + space.size
    if None in solved[1:moved]:
        return _no_width(f"the solve with {', '.join(lost)} failed")
    # a range one end of which cannot be solved says nothing, and takes nothing from the others
    ends = zip(solved[moved::2], solved[moved + 1 :: 2], strict=True)
    pairs = {key: pair for key, pair in zip(ranges, ends, strict=True) if None not in pair}
    ranges = {key: ranges[key] for key in pairs}
    solved = [*solved[:moved], *(one for pair in pairs.values() for one in pair)]
    misfits = []
    for site, name in rows:
        brief = group.briefs[site]
        table, how = brief.observed[name], brief.compared[name]
        series = np.array([one[site].simulated[name] for one in solved])
        kept = np.isfinite(series).all(axis=0)  # a well may dry in one of the solves
        if not kept.any():
            return _no_width(f"{name} gave no finite value in one of the solves around the answer")
        series = series[:, kept]
        if not how["signed"] and how["accuracy"] is None and series.shape[1] <= space.size:
            return _no_width(
                f"{series.shape[1]} observations of {name} cannot say how sure {space.size} values "
                "are, give the accuracy of the measurements"
            )
        stations = table["station"].astype("category").cat.codes.to_numpy()[kept]
        times = table["time"].to_numpy()[kept]
        days = None if np.isnat(times).any() else (times - times[0]) / np.timedelta64(1, "D")
        signed = None
        if how["signed"]:
            gap = series[:, 0] - table["observed"].iloc[0]
            signed = Signed(
                float(gap[0]), gap[1 : 1 + space.size], gap[1 + space.size :].reshape(-1, 2)
            )
        misfits.append(
            Misfit(
                name if len(group.places) == 1 else f"{site}/{name}",
                how["metric"],
                how["share"] * group.weights[site] / sum(group.weights.values()),
                series[0],
                table["observed"].to_numpy()[kept],
                stations,
                series[1 : 1 + space.size],
                series[1 + space.size :].reshape(len(ranges), 2, series.shape[1]),
                how["accuracy"],
                signed,
                days,
                how["step_days"],
                getattr(stage.options.targets[name], "scoring", MetricNumbers()),
            )
        )
    played = [
        (float(t.point[0]), t.score.signed)
        for t in result.trials
        if not t.failed and t.score.signed is not None
    ]
    found = linearised(
        space,
        point,
        step,
        misfits,
        ranges,
        seed=result.seed,
        played=played,
        numbers=stage.options.widths,
    )
    if not result.settled:
        found.sentences.insert(0, "The search did not converge, so the best value may be elsewhere")
    if lost:
        found.sentences.append(
            f"the solve with {', '.join(lost)} failed, so its range says nothing"
        )
    return {
        "widths": {name: dataclasses.asdict(width) for name, width in found.widths.items()},
        "together": [list(pair) for pair in found.together],
        "shifts": [dataclasses.asdict(shift) for shift in found.shifts],
        "sentences": found.sentences,
    }


def _no_width(why: str) -> dict:
    """Build the answer of `widths_of` when no width can be given.

    Parameters
    ----------
    why : str
        Reason, in words.

    Returns
    -------
    dict
        Empty widths with one sentence that says why.
    """
    return {"widths": {}, "together": [], "shifts": [], "sentences": [f"No width: {why}"]}


def _solved(
    stage: Stage, group: Group, why: str, values: Mapping[str, float], changes: dict | None
) -> dict[str, Score] | None:
    """The score of each site at these values, from the journal or from a solve. None if one fails.

    Parameters
    ----------
    stage : Stage
        What the searches of the session share.
    group : Group
        Sites of this search.
    why : str
        Why the point is solved, written in the journal.
    values : Mapping[str, float]
        Value of each parameter of the point.
    changes : dict | None
        SI values of other keys of the project, None when none moved.

    Returns
    -------
    dict[str, Score] | None
        Score of each site, None if one solve fails.
    """
    started = time.perf_counter()
    scores, lines, error, known = {}, {}, None, True
    for site, place in group.places.items():
        on, key = group.shared.on(site, values), group.briefs[site].key
        score = stage.journal.known(key, on | (changes or {}))
        if score is None or not score.simulated:
            known = False
            try:
                score = stage.play_one(place, on, None, changes)
            except Exception as failure:  # noqa: BLE001 - it costs the width, not the answer
                score, error = None, what_failed(failure)
        series = None if score is None else series_of(stage, group, site, on, score, changes)
        lines[site] = case_line(key, on, score, changes=changes, series=series, error=error)
        if score is not None:
            scores[site] = score
    if not known:
        stage.journal.add(
            line_of(
                group.phase.name,
                group.site,
                None,
                values,
                None if error else group.score_of(scores),
                lines,
                error=error,
                seconds=time.perf_counter() - started,
                why=why,
            )
        )
    return None if error else scores
