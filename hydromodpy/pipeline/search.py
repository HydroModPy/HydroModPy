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
from hydromodpy.calibration.options import (
    CalibrationOptions,
    PhaseOptions,
    ReportNumbers,
    method_of,
)
from hydromodpy.calibration.search import Result, Search, drive
from hydromodpy.calibration.sharing import Shared
from hydromodpy.calibration.uncertainty import Misfit, Signed, linearised, steps
from hydromodpy.calibration.workers import Workers
from hydromodpy.call import Call, Clock
from hydromodpy.errors import CalibrationError
from hydromodpy.events import count, doing, note, warn
from hydromodpy.io import sha256_value
from hydromodpy.pipeline.trial import Brief, Played, play_trial, record_trial
from hydromodpy.runs.folder import stem_of
from hydromodpy.scoring import MetricNumbers


@dataclass(frozen=True)
class Group:
    """The sites of one search, and what it needs to play a trial on each."""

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
        """The score of a trial: the weighted mean over the sites."""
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
    """What the searches of a session share."""

    journal: Journal
    call: Call
    options: CalibrationOptions
    sites: tuple[str, ...]
    workers: Workers
    clock: Clock
    on_trial: Callable[[dict], None] | None = None
    lock: threading.Lock = field(default_factory=threading.Lock)

    def each_of(self, items: list, function: Callable[[Any], Any]) -> list:
        """The function on every item, side by side in threads: the processes do the work.

        The first error ends the others too, and is raised once nothing runs any more: a site that
        went on would write in a session that is over.
        """
        if len(items) == 1:
            return [function(items[0])]
        threads = ThreadPoolExecutor(self.options.parallel)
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
        """The score of one solve on one site, in a free process."""
        limit_s = self.options.trial_limit
        played: Played = self.workers.call(
            play_trial, place, values, worth, limit_s, changes, near=place, limit_s=limit_s
        )
        with self.lock:
            self.clock.merge(Clock(totals=played.clock))
        for text in played.warnings:
            warn(text)
        return played.score


def search_group(
    stage: Stage, group: Group, at_once: int, keep: str | int, last: bool
) -> tuple[Result, dict]:
    """Look for the values of a group of sites, keep its best trials as runs, and say how sure."""
    phase, trials = group.phase, Trials(stage, group, keep)
    name, options = method_of(phase.method or stage.options.method)
    space = group.shared.space
    signed = all(brief.signed for brief in group.briefs.values())
    asked = phase.max_trials or stage.options.max_trials
    seeking = Search(
        space,
        name,
        max_trials=asked,
        seed=stage.options.seed,
        parallel=at_once,
        known=trials.known,
        signed=signed,
        stopping=stage.options.stopping,
        **options,
    )
    if seeking.method.signed and not signed:
        raise CalibrationError(
            f"{seeking.name} follows a misfit that has a sign, which the targets of "
            f"{phase.name} do not give: use the metric distance_gap or mean_gap, or another "
            "method",
            code="E602",
        )
    lowest = math.inf

    def ended(trial: Trial) -> None:
        nonlocal lowest
        trials.ended(trial)
        count(trial.number, seeking.max_trials, f"{trial.number} of {seeking.max_trials} trials")
        if not trial.failed and trial.cost < lowest:
            lowest = trial.cost
            values = ", ".join(f"{name} {value:.3g}" for name, value in trial.values.items())
            note(f"trial {trial.number}, cost {lowest:.4g}, {values}")

    where = "" if group.site is None else f"{group.site} "
    with doing(stage.call, f"{where}search"):
        result = drive(seeking, trials.play, stage.call, ended, stage.workers.give_up)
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
        "max_trials": result.max_trials,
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
        "laws": group.shared.laws(result.values),
        "uncertainty": sure,
        "sample": sample_of(result, stage.options.report.kept_draws),
    }


def sample_of(
    result: Result, kept: int = ReportNumbers().kept_draws
) -> list[dict[str, float]] | None:
    """The posterior sample of a phase in SI, at most `kept` even draws, None for a point."""
    points = result.answer.sample
    if points is None:
        return None
    even = np.unique(np.linspace(0, len(points) - 1, min(len(points), kept)).astype(int))
    return [result.space.values(points[i]) for i in even]


def at_bounds(result: Result, share: float = ReportNumbers().at_bound_share) -> list[str]:
    """The parameters whose value ended within `share` of its range from one of its bounds."""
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
        self.session, self.group, self.keep = stage, group, keep
        self.wanted = {"best": 1, "none": 0, "all": math.inf}.get(keep, keep)
        self.scores: dict[Mark, dict[str, Score]] = {}  # of each point, by site
        self.costs: dict[Mark, float] = {}
        self.written: dict[Mark, set[int | None]] = {}

    def known(self, values: Mapping[str, float]) -> Score | None:
        """The score of a point a former trial solved on every site."""
        scores = {}
        for site, brief in self.group.briefs.items():
            one = self.session.journal.known(brief.key, self.group.shared.on(site, values))
            if one is None:
                return None
            scores[site] = one
        self.scores[mark_of(values)] = scores
        return self._told(values, scores)

    def _told(self, values: Mapping[str, float], scores: dict[str, Score]) -> Score:
        score = self.group.score_of(scores)
        with self.session.lock:
            self.costs[mark_of(values)] = score.cost
        return score

    def _worth(self) -> list[dict[str, float]]:
        """The points whose flow may still become a run: the best ones so far."""
        with self.session.lock:
            ranked = sorted(self.costs, key=self.costs.get)
        return [dict(mark) for mark in ranked[: None if self.wanted == math.inf else self.wanted]]

    def play(self, trial: Trial) -> Score:
        """Play a trial on every site of the group, and write its line."""
        started = time.perf_counter()
        sites = list(self.group.places)
        worth = self._worth() if self.wanted else None
        on = {site: self.group.shared.on(site, trial.values) for site in sites}
        outcome: dict[str, Score | Exception] = {}

        def one(site: str) -> None:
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
        """Write the line of a trial that was read back, or solved before it was asked."""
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
        found = [n for n in workers.each(record_trial, place, values, name, facts, score) if n]
        if found:
            return found[0]
        again = partial(record_trial, solve_again=True)
        return workers.call(again, place, values, name, facts, score, near=place)


# -- how sure ---------------------------------------------------------------------------------------


def widths_of(stage: Stage, group: Group, result: Result) -> dict:
    """How far each value can be trusted, from a few more solves around the answer.

    One solve moves each parameter by a step, and two take each parameter of `fixed_range` at the
    ends of its range. Each solve is written in the journal, so a session that goes on finds it.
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
    return {"widths": {}, "together": [], "shifts": [], "sentences": [f"No width: {why}"]}


def _solved(
    stage: Stage, group: Group, why: str, values: Mapping[str, float], changes: dict | None
) -> dict[str, Score] | None:
    """The score of each site at these values, from the journal or from a solve. None if one fails."""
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
