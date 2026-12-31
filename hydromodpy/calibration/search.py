"""The search of the values that make a cost least, for any cost function.

    result = search(lambda p: rmse(my_model(p["K"], p["Sy"]), heads),
                    {"K": Parameter(1e-7, 1e-3, scale="log"), "Sy": Parameter(0.01, 0.3)},
                    method="scipy_nelder_mead", max_trials=80)
    result.values, result.best.cost

`search` plays the loop. `Search` leaves it to the caller, trial by trial:

    seeking = Search(parameters, method="cma_es", max_trials=80)
    while trials := seeking.ask(4):
        for trial in trials:
            seeking.tell(trial, my_cost(trial.values))
    result = seeking.result()

The loop knows no model. It plays the trials in parallel, gives back the score of a point it has
already seen, counts the trials, and stops on the rule of the method, on the budget, or after
`failures_in_a_row` trials that all failed (`StoppingNumbers`). A calibration of a project is this same loop, with a cost
that plays the solver (`pipeline/trial.py`).
"""

from __future__ import annotations

import dataclasses
import math
import time
from collections import deque
from collections.abc import Callable, Mapping
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from contextvars import copy_context
from dataclasses import dataclass
from typing import Any

import numpy as np
from pydantic import ValidationError

from hydromodpy.call import Call, check_stop
from hydromodpy.errors import CalibrationError
from hydromodpy.options import Numbers, expert

from .method import Answer, Ask, BudgetSpent, Method, Score, Trial, best_of, what_failed
from .methods import default_method, method_named
from .parameters import Parameter, Space, rounded

STOP_CHECK_S = 0.2
"""Seconds between two looks at the stop flag while the trials run."""


# %% options
class StoppingNumbers(Numbers):
    """[calibration.stopping] when a search ends, beside the rule of its method."""

    open_budget: int = expert(
        100,
        ge=1,
        description="Trials of a method that has no count of its own, when max_trials is auto.",
    )
    failures_in_a_row: int = expert(
        5,
        ge=1,
        description="Trials that end with an error one after the other before the search gives "
        "up: what makes five neighbours fail is in the project, and the next one would fail too.",
    )


# %% one search, told trial by trial
@dataclass(frozen=True)
class Result:
    """What a search found.

    Parameters
    ----------
    space : Space
        Space of the search.
    method : str
        Name of the method.
    seed : int
        Seed of the random draws.
    max_trials : int
        Budget of trials.
    trials : list[Trial]
        Trials in the order of their numbers.
    answer : Answer
        What the method concluded.
    status : str
        `settled`, `budget` when the trials ran out first, or `failures`.
    """

    space: Space
    method: str
    seed: int
    max_trials: int
    trials: list[Trial]  # in the order of their numbers
    answer: Answer
    status: str  # "settled", "budget" when the trials ran out first, "failures"

    @property
    def best(self) -> Trial:
        """The trial the method answers."""
        return self.answer.trial

    @property
    def values(self) -> dict[str, float]:
        """The SI value of each parameter in the answer."""
        return self.best.values

    @property
    def settled(self) -> bool:
        """Whether the search ended by the rule of its method."""
        return self.status == "settled"

    def sample(self) -> dict[str, np.ndarray]:
        """The SI values of the posterior sample, for a method that gives one.

        Returns
        -------
        dict[str, np.ndarray]
            Parameter name -> values of the posterior sample, SI.

        Raises
        ------
        CalibrationError
            When the method gives no sample.
        """
        if self.answer.sample is None:
            raise CalibrationError(
                f"{self.method} gives a point, not a sample: use a method that draws a chain",
                code="E602",
            )
        rows = [self.space.values(point) for point in self.answer.sample]
        return {name: np.array([row[name] for row in rows]) for name in self.space.names}


class Search:
    """One search, told trial by trial. `search` drives one, and so may a script."""

    def __init__(
        self,
        parameters: Mapping[str, Parameter] | Space,
        method: str | Method | None = None,
        *,
        max_trials: int | str = "auto",
        seed: int = 0,
        parallel: int = 1,
        known: Callable[[dict[str, float]], Score | None] | None = None,
        signed: bool = False,
        stopping: StoppingNumbers = StoppingNumbers(),
        **options: Any,
    ) -> None:
        """Set up a search and take the first points of its method.

        Parameters
        ----------
        parameters : Mapping[str, Parameter] | Space
            Parameter name -> its `Parameter`, or a `Space`.
        method : str | Method | None, optional
            Name of a method or its `Method` row, None to take `default_method`.
        max_trials : int | str, optional
            Number of trials, `auto` takes the count of the method or `open_budget`.
        seed : int, optional
            Seed of the random draws.
        parallel : int, optional
            Number of trials played at once.
        known : Callable[[dict[str, float]], Score | None] | None, optional
            Gives the past score of a set of values, None when unknown.
        signed : bool, optional
            True when the targets give a signed misfit, for the default method.
        stopping : StoppingNumbers, optional
            When the search ends, from `[calibration.stopping]`.
        **options : Any
            Options of the method.

        Raises
        ------
        CalibrationError
            When the method, its options, `parallel` or the budget are refused.
        """
        self.space = parameters if isinstance(parameters, Space) else Space(dict(parameters))
        self.name, self.method = method_named(method or default_method(self.space, signed))
        self.options = _options(self.name, self.method, options)
        if parallel < 1:
            raise CalibrationError(f"parallel is {parallel}: play one trial at least", code="E602")
        self.seed, self.parallel, self._known = seed, parallel, known
        self.stopping = stopping
        self._refuse_a_wrong_space()
        self.max_trials = self._budget(max_trials)
        self.finished: dict[int, Trial] = {}
        self._asked = 0  # trials the method asked, which is the number of the last one
        self._sent = 0  # trials the method has seen
        self._ended = 0  # trials that ended without one before them that still runs
        self._streak = 0  # errors in a row at the end of those
        self._queue: deque[Trial] = deque()  # asked and not handed out yet
        self._guesses: deque[Trial] = deque()
        self._scored: dict[tuple, Trial] = {}  # every point played, by its rounded values
        self._waiting: dict[tuple, list[int]] = {}  # numbers that wait for a point being played
        self._spent = False
        self._cut = 0  # number of the first trial of a batch the budget cut short, 0 for none
        self._broke: Exception | None = None  # what the method itself raised
        self._answer: Answer | None = None
        self._status = ""
        self._proposals = self.method.propose(
            self.space, self.options, np.random.default_rng(seed), self.max_trials
        )
        self._advance(first=True)

    def _refuse_a_wrong_space(self) -> None:
        """Refuse several parameters for a method that takes one.

        Raises
        ------
        CalibrationError
            When the space has more parameters than the method takes.
        """
        if self.method.one_parameter and self.space.size != 1:
            raise CalibrationError(
                f"{self.name} looks for one parameter and got {', '.join(self.space.names)}: "
                "give one per phase or use another method",
                code="E602",
            )

    def _budget(self, asked: int | str) -> int:
        """The number of trials: the one asked, else the count of the method, else `open_budget`.

        Parameters
        ----------
        asked : int | str
            Number of trials asked, or `auto`.

        Returns
        -------
        int
            Budget of trials.

        Raises
        ------
        CalibrationError
            When the number asked is below one.
        """
        if asked != "auto":
            if int(asked) < 1:
                raise CalibrationError(
                    f"max_trials is {asked}: give one trial at least", code="E602"
                )
            return int(asked)
        count = self.method.trials
        return self.stopping.open_budget if count is None else count(self.space, self.options)

    # -- between the loop and the method ----------------------------------------------------------

    @property
    def done(self) -> bool:
        """Whether the search ended."""
        return self._answer is not None

    def ask(self, n: int = 1) -> list[Trial]:
        """Up to `n` trials to play now. None when the search ended, or waits for trials that run.

        Parameters
        ----------
        n : int, optional
            Most trials to hand out.

        Returns
        -------
        list[Trial]
            Trials to play now.
        """
        out: list[Trial] = []
        while len(out) < n and not self.done:
            if self._queue:
                out.append(self._queue.popleft())
            elif not self._advance():
                break
        while len(out) < n and not self.done and self._guesses:
            guess = self._guesses.popleft()
            if self._key(guess) not in self._scored and self._key(guess) not in self._waiting:
                self._waiting[self._key(guess)] = []
                out.append(guess)
        return out

    def tell(self, trial: Trial, score: Score | float | Exception, seconds: float = 0.0) -> None:
        """The score of a trial, a plain cost, or the error that stopped it.

        Parameters
        ----------
        trial : Trial
            Trial that was played, from `calibration.search.Search.ask`.
        score : Score | float | Exception
            Score of the trial, its cost as a number, or the error that stopped it.
        seconds : float, optional
            Duration of the trial, in s.
        """
        error = None
        if isinstance(score, Exception):
            error, score = what_failed(score), None
        elif not isinstance(score, Score):
            score = Score(float(score))
        if score is not None and not math.isfinite(score.cost):
            score = dataclasses.replace(score, cost=math.inf)
        if score is not None and score.signed is not None and not math.isfinite(score.signed):
            score = dataclasses.replace(score, signed=None)
        key = self._key(trial)
        ended = dataclasses.replace(trial, score=score, error=error, seconds=seconds)
        self._scored[key] = ended
        for rank, number in enumerate(self._waiting.pop(key, [])):
            self._finish(dataclasses.replace(ended, number=number, known=rank > 0))

    def result(self) -> Result:
        """What was found. The search has to be over.

        Returns
        -------
        Result
            The result of the search.

        Raises
        ------
        CalibrationError
            When the search is not over or no trial gave a score.
        """
        if self._answer is None:
            raise CalibrationError("the search is not over, tell every trial first", code="E600")
        trials = [self.finished[k] for k in sorted(self.finished)]
        answer = self._answer
        if answer.trial is None:
            answer = dataclasses.replace(answer, trial=best_of(trials))
        if answer.trial is None:
            errors = [t.error for t in trials if t.error] or ["the model gave nothing to score"]
            raise CalibrationError(
                f"none of the {len(trials)} trials gave a score, the last one says: {errors[-1]}",
                code="E600",
            )
        return Result(
            self.space, self.name, self.seed, self.max_trials, trials, answer, self._status
        )

    @staticmethod
    def _key(trial: Trial) -> tuple:
        """Give the key that recognizes a trial by its values.

        Parameters
        ----------
        trial : Trial
            Trial of this search.

        Returns
        -------
        tuple
            Rounded values of the parameters.
        """
        return tuple(rounded(trial.values).values())

    def _finish(self, trial: Trial) -> None:
        """Keep a trial, and give up when the last ones all failed.

        They are counted in the order of their numbers, up to the first one that still runs, so the
        search ends on the same trials whatever `parallel` and the time each one takes.

        Parameters
        ----------
        trial : Trial
            Ended trial with its number.
        """
        self.finished[trial.number] = trial
        while (ended := self.finished.get(self._ended + 1)) is not None and not self.done:
            self._ended += 1
            self._streak = 0 if ended.error is None else self._streak + 1
            if self._streak >= self.stopping.failures_in_a_row:
                says = f"{self._streak} trials failed in a row"
                self._end(Answer(settled=False, says=says), "failures")

    def _end(self, answer: Answer | None, status: str) -> None:
        """Keep the answer and the status, and drop the points not played.

        Parameters
        ----------
        answer : Answer | None
            Answer of the method, None for an empty one.
        status : str
            `settled`, `budget` or `failures`.
        """
        self._answer, self._status = answer or Answer(), status
        self._queue.clear()
        self._guesses.clear()

    def _due(self) -> list[Trial] | None:
        """The trials to give to the method for its next points, None when one still runs.

        Returns
        -------
        list[Trial] | None
            Ended trials the method has not seen yet.
        """
        last = self._asked if not self.method.streams else self._asked + 1 - self.parallel
        due = range(self._sent + 1, max(last, self._sent) + 1)
        if any(number not in self.finished for number in due):
            return None
        return [self.finished[number] for number in due]

    def _advance(self, first: bool = False) -> bool:
        """Give the method its trials and take its next points. False when it has to wait.

        Parameters
        ----------
        first : bool, optional
            True for the first call, which starts the generator of the method.

        Returns
        -------
        bool
            False when the search ended or waits.
        """
        if self._broke is not None:
            raise self._broke
        if self.done:
            return False
        if self._spent or self._cut:
            return self._spend()
        due = self._due()
        if due is None:
            return False
        self._sent += len(due)
        try:
            asked = next(self._proposals) if first else self._proposals.send(due)
            asked = asked if isinstance(asked, Ask) else Ask(asked)
            points = np.atleast_2d(np.asarray(asked.points, dtype=float))
            left = self.max_trials - self._asked
            if left == 0:
                return self._spend()
            if len(points) > left:
                self._cut = self._asked + 1
            self._propose(points[:left], asked.guesses if len(points) < left else ())
        except StopIteration as stop:
            answer = stop.value or Answer()
            self._end(answer, "settled" if answer.settled else "budget")
            return False
        except Exception as error:
            self._broke = error  # a generator that raised is over, and would look settled
            raise
        return True

    def _spend(self) -> bool:
        """End a method that asks for more trials than it has, once the last ones are over.

        A method reads whole batches, so it is not given one the budget cut short. The answer may
        still be a trial of that batch.

        Returns
        -------
        bool
            Always False.
        """
        self._spent = True
        if len(self.finished) < self._asked:
            return False
        try:
            self._proposals.throw(BudgetSpent())
            answer = None  # it asked again instead of ending
        except BudgetSpent:
            answer = None
        except StopIteration as stop:
            answer = stop.value
        if self._cut and answer is not None and answer.trial is not None:
            last = [self.finished[number] for number in range(self._cut, self._asked + 1)]
            answer = dataclasses.replace(answer, trial=best_of([answer.trial, *last]))
        self._end(answer, "budget")
        return False

    def _propose(self, points: np.ndarray, guesses: Any) -> None:
        """Number the points, and finish at once the ones whose score is known.

        Parameters
        ----------
        points : np.ndarray
            Points the method asked, (n, size), on the scale of the search. Set in
            `calibration.search.Search._advance`.
        guesses : Any
            Points it may ask next. Set in `calibration.search.Search._advance`.
        """
        for point in points:
            self._asked += 1
            trial = Trial(self._asked, point, self.space.values(point))
            key = self._key(trial)
            if key not in self._scored and key not in self._waiting and self._known is not None:
                score = self._known(trial.values)
                if score is not None:
                    self._scored[key] = dataclasses.replace(trial, score=score, known=True)
            if key in self._scored:
                before = self._scored[key]
                again = before.known or before.number != 0
                self._scored[key] = dataclasses.replace(before, number=trial.number)
                self._finish(dataclasses.replace(before, number=trial.number, known=again))
            elif key in self._waiting:
                self._waiting[key].append(trial.number)
            else:
                self._waiting[key] = [trial.number]
                self._queue.append(trial)
        self._guesses = deque(
            Trial(0, point, self.space.values(point))
            for point in np.asarray(guesses, dtype=float).reshape(-1, self.space.size)
        )


# %% playing a search to its end
def _options(name: str, method: Method, given: Mapping[str, Any]) -> Any:
    """The options of a method, refused in one line.

    Parameters
    ----------
    name : str
        Name of the method, for the refusal. From `calibration.methods.method_named`.
    method : Method
        Row of the method. From `calibration.methods.method_named`.
    given : Mapping[str, Any]
        Option name -> value.

    Returns
    -------
    Any
        The options object of the method.

    Raises
    ------
    CalibrationError
        When an option is unknown or refused.
    """
    try:
        return method.Options(**given)
    except ValidationError as error:
        first = error.errors()[0]
        key = ".".join(map(str, first["loc"])) or "options"
        known = ", ".join(method.Options.model_fields) or "none"
        what = "no such option" if first["type"] == "extra_forbidden" else first["msg"]
        raise CalibrationError(
            f"{name}, {key}: {what.removeprefix('Value error, ')}, the options are {known}",
            code="E602",
        ) from None


def drive(
    seeking: Search,
    play: Callable[[Trial], Score | float],
    call: Call | None = None,
    on_trial: Callable[[Trial], None] | None = None,
    give_up: Callable[[], None] | None = None,
) -> Result:
    """Play a search to its end, `seeking.parallel` trials at once, and give its result.

    The trials run in threads, or in this one when they run one by one. `on_trial` sees each trial in
    the order of the numbers. After an error `give_up` ends the trials that run, and they are waited
    for. Without it they are left to end by themselves.

    Parameters
    ----------
    seeking : Search
        The search to play. Set in `calibration.search.search` or `pipeline.search.search_group`.
    play : Callable[[Trial], Score | float]
        Gives the score or the cost of one trial.
    call : Call | None, optional
        Carries the stop flag of the work, None for none.
    on_trial : Callable[[Trial], None] | None, optional
        Sees each ended trial in the order of the numbers.
    give_up : Callable[[], None] | None, optional
        Ends the trials that run after an error. From `Workers.give_up`.

    Returns
    -------
    Result
        The result of the search.
    """
    executor = ThreadPoolExecutor(seeking.parallel) if seeking.parallel > 1 else None
    running: dict[Future, Trial] = {}
    shown = 0
    try:
        while True:
            for trial in seeking.ask(seeking.parallel - len(running)):
                if executor is None:
                    seeking.tell(trial, *_timed(play, trial))
                else:
                    running[executor.submit(copy_context().run, _timed, play, trial)] = trial
            while on_trial is not None and shown + 1 in seeking.finished:
                shown += 1
                on_trial(seeking.finished[shown])
            if call is not None:
                check_stop(call)
            if seeking.done or (executor is not None and not running):
                break
            ended, _ = wait(running, timeout=STOP_CHECK_S, return_when=FIRST_COMPLETED)
            for future in ended:
                seeking.tell(running.pop(future), *future.result())
    except BaseException:
        if give_up is not None:
            give_up()
        raise
    finally:
        if executor is not None:
            executor.shutdown(wait=give_up is not None, cancel_futures=True)
    return seeking.result()


def _timed(play: Callable[[Trial], Score | float], trial: Trial) -> tuple[Any, float]:
    """The score of a trial, or its error, and its seconds. A stop goes through.

    Parameters
    ----------
    play : Callable[[Trial], Score | float]
        Gives the score or the cost of one trial.
    trial : Trial
        Trial to play.

    Returns
    -------
    score : Any
        Score of the trial, or the error that stopped it.
    seconds : float
        Duration of the trial, in s.
    """
    started = time.perf_counter()
    try:
        score = play(trial)
        if not isinstance(score, Score):
            score = Score(float(score))  # a cost that returns nothing is a trial that failed
    except Exception as error:  # noqa: BLE001 - a trial that fails is a result of the search
        score = error
    return score, time.perf_counter() - started


def search(
    cost: Callable[[dict[str, float]], Score | float],
    parameters: Mapping[str, Parameter] | Space,
    method: str | Method | None = None,
    *,
    max_trials: int | str = "auto",
    seed: int = 0,
    parallel: int = 1,
    known: Callable[[dict[str, float]], Score | None] | None = None,
    on_trial: Callable[[Trial], None] | None = None,
    call: Call | None = None,
    stopping: StoppingNumbers = StoppingNumbers(),
    **options: Any,
) -> Result:
    """Look for the values that make `cost` least.

    `cost` gets the SI values by name and gives a number, or a `Score` when it has more to say.
    `method` is a name of `METHODS` or a `Method` of your own, `options` are its options. Without a
    method, the simplex of Nelder and Mead. With `parallel`, the cost runs in threads.

    Parameters
    ----------
    cost : Callable[[dict[str, float]], Score | float]
        Gets the SI values by name and gives a number or a `Score`.
    parameters : Mapping[str, Parameter] | Space
        Parameter name -> its `Parameter`, or a `Space`.
    method : str | Method | None, optional
        Name of a method or its `Method` row, None to take `default_method`.
    max_trials : int | str, optional
        Number of trials, `auto` takes the count of the method or `open_budget`.
    seed : int, optional
        Seed of the random draws.
    parallel : int, optional
        Number of trials played at once.
    known : Callable[[dict[str, float]], Score | None] | None, optional
        Gives the past score of a set of values, None when unknown.
    on_trial : Callable[[Trial], None] | None, optional
        Sees each ended trial in the order of the numbers.
    call : Call | None, optional
        Carries the stop flag of the work, None for none.
    stopping : StoppingNumbers, optional
        When the search ends, from `[calibration.stopping]`.
    **options : Any
        Options of the method.

    Returns
    -------
    Result
        The result of the search.
    """
    seeking = Search(
        parameters,
        method,
        max_trials=max_trials,
        seed=seed,
        parallel=parallel,
        known=known,
        stopping=stopping,
        **options,
    )
    return drive(seeking, lambda trial: cost(trial.values), call, on_trial)
