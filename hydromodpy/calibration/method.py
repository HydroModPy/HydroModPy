"""What a search method is: a function that proposes points and reads their scores.

A method is written from top to bottom, as in its paper. It proposes points with `yield`, and gets
the trials of these points back at the same place:

    def random_search(space, options, rng, budget):
        '''Independent draws from the prior.'''
        yield space.draw(budget, rng)

    def halving(space, options, rng, budget):
        '''The zero of an increasing misfit of one parameter.'''
        low, high = space.low[0], space.high[0]
        while high - low > options.width:
            middle = 0.5 * (low + high)
            trial, = yield [[middle]]
            low, high = (low, middle) if trial.signed > 0 else (middle, high)
        return Answer(trial, bracket=(low, high))

It knows nothing of the model, the disk or the processes. The rules between it and the loop
(`search.py`) are:

- it yields an array (n, space.size) on the scale of the search, and gets the n trials back in the
  same order, once all of them ended;
- a trial that gave no cost is among them: `trial.failed` is true and `trial.cost` is `FAILED_COST`;
- it draws every random number from `rng`, so a seed gives the same points again, however many trials
  run at once;
- `budget` is the number of trials it may ask for. Past it, `BudgetSpent` is raised at its `yield`.
  A method that has more to say than the best trial, a chain for instance, catches it and returns
  its `Answer`;
- it returns an `Answer`, or nothing when the best trial is the answer.

A method that works one point at a time may name the points it would ask next, in the order it would
want them: `yield Ask(points, guesses)`. They are played on the places left idle, and count only if
the method then asks for them, so the path is the one of a search without them.

A method that needs no batch sets `streams = True` in its row. It yields one point at a time and is
asked for the next one as soon as a place is free. Each `yield` gives it the trials it has not seen,
in the order of their numbers, up to `parallel` trials behind and possibly none. The points then
depend on the seed and on `parallel`.

To add a method, write its function and its options in a file of `methods/`, and its row in the
`METHODS` of this file. A script passes the row itself: `search(cost, space, Method(halving, ...))`.
"""

from __future__ import annotations

import math
import traceback
from collections.abc import Callable, Generator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np

from hydromodpy.errors import HmpError
from hydromodpy.options import Options

from .parameters import Space

FAILED_COST = 1e12
"""The cost of a trial that gave none. It is finite, because a population takes means of costs."""


class BudgetSpent(Exception):
    """Raised at the `yield` of a method when the trials it was given are used up."""


@dataclass(frozen=True)
class Score:
    """What one trial is worth. A cost function may also give a plain number, which is the cost.

    Parameters
    ----------
    cost : float
        Value to make as small as possible, infinite when the model gives nothing to score.
    signed : float | None, optional
        Misfit with its sign, zero at the answer, for a bisection.
    parts : dict[str, float], optional
        What the cost is made of, by name.
    simulated : dict[str, np.ndarray], optional
        Simulated values at the observations, by target.
    log_likelihood : float | None, optional
        Log-likelihood of the observations, None when their accuracy is unknown.
    sizes : dict[str, int], optional
        Number of observations behind each part.
    """

    cost: float  # to be made as small as possible, infinite when the model gives nothing to score
    signed: float | None = None  # the misfit with its sign, zero at the answer, for a bisection
    parts: dict[str, float] = field(default_factory=dict)  # what the cost is made of
    simulated: dict[str, np.ndarray] = field(default_factory=dict)  # at the observations, by target
    log_likelihood: float | None = None  # of the observations, when their accuracy is known
    sizes: dict[str, int] = field(default_factory=dict)  # observations behind each part


@dataclass(frozen=True)
class Trial:
    """One point, and its score once it was played.

    Parameters
    ----------
    number : int
        Order in which the method proposed it, from 1, 0 for a guess not asked yet.
    point : np.ndarray
        Point on the scale of the search.
    values : dict[str, float]
        Parameter name -> value, SI.
    score : Score | None, optional
        Score of the point, None before it is played or when it failed.
    error : str | None, optional
        Why it has no score.
    seconds : float, optional
        Duration of the solve, in s.
    known : bool, optional
        True when the score was there already and nothing was solved.
    """

    number: int  # from 1, in the order the method proposed them; 0 for a guess not asked yet
    point: np.ndarray  # on the scale of the search
    values: dict[str, float]  # SI
    score: Score | None = None
    error: str | None = None  # why it has no score
    seconds: float = 0.0
    known: bool = False  # the score was there already, nothing was solved

    @property
    def failed(self) -> bool:
        """Whether the trial ended without a cost."""
        return self.score is None or not math.isfinite(self.score.cost)

    @property
    def cost(self) -> float:
        """The cost, `FAILED_COST` for a trial without one."""
        return FAILED_COST if self.failed else self.score.cost

    @property
    def signed(self) -> float | None:
        """The misfit with its sign. A trial without a cost may have one: an empty network does."""
        return None if self.score is None else self.score.signed


@dataclass(frozen=True)
class Ask:
    """Points to play now, and the ones that may be asked next.

    Parameters
    ----------
    points : Any
        Points to play now, on the scale of the search.
    guesses : Any, optional
        Points that may be asked next.
    """

    points: Any
    guesses: Any = ()


@dataclass(frozen=True)
class Answer:
    """What a method concludes.

    Parameters
    ----------
    trial : Trial | None, optional
        Trial the method answers, None for the one of least cost.
    bracket : tuple[float, float] | None, optional
        Two points around a root, on the scale of the search.
    sample : np.ndarray | None, optional
        Points of the posterior, (n, size), on the scale of the search.
    settled : bool, optional
        False when the rule of the method was not met.
    says : str, optional
        One sentence for the report.
    """

    trial: Trial | None = None  # the trial it answers, the one of least cost when None
    bracket: tuple[float, float] | None = None  # two points around a root, scale of the search
    sample: np.ndarray | None = None  # points of the posterior, (n, size), scale of the search
    settled: bool = True  # False when its own rule was not met
    says: str = ""  # one sentence for the report


Proposals = Generator[Any, list[Trial], Answer | None]
"""What a method returns when it is called: a generator of points."""


@dataclass(frozen=True)
class Method:
    """One row of `METHODS`: the function, its options, and what the loop must know of it.

    Parameters
    ----------
    propose : Callable[[Space, Any, np.random.Generator, int], Proposals]
        Function that proposes the points and reads their trials.
    Options : type[Options], optional
        Options class of the method.
    trials : Callable[[Space, Any], int] | None, optional
        Budget of the method when none is asked.
    streams : bool, optional
        True when the method yields one point at a time, with no batch.
    one_parameter : bool, optional
        True when the method takes one parameter only.
    signed : bool, optional
        True when it reads the sign of the misfit.
    walks : bool, optional
        True when it goes from a start or a first draw towards one minimum, so another start may end
        elsewhere. False for a plan of points, a bisection and a chain.
    """

    propose: Callable[[Space, Any, np.random.Generator, int], Proposals]
    Options: type[Options] = Options
    trials: Callable[[Space, Any], int] | None = None  # its budget when none is asked
    streams: bool = False
    one_parameter: bool = False
    signed: bool = False  # it reads the sign of the misfit
    walks: bool = True  # another start may end elsewhere


def best_of(trials: list[Trial]) -> Trial | None:
    """The trial of least cost, the first one when several share it.

    Parameters
    ----------
    trials : list[Trial]
        Trials that were played.

    Returns
    -------
    Trial | None
        The trial, None when all failed.
    """
    scored = [trial for trial in trials if not trial.failed]
    return min(scored, key=lambda trial: (trial.cost, trial.number), default=None)


def where_from(error: Exception) -> str:
    """The file and the line that raised an error.

    Parameters
    ----------
    error : Exception
        Exception with a traceback.

    Returns
    -------
    str
        File name and line, or `no line`.
    """
    frames = traceback.extract_tb(error.__traceback__)
    return f"{Path(frames[-1].filename).name}, line {frames[-1].lineno}" if frames else "no line"


def what_failed(error: Exception) -> str:
    """Why a trial gave no score, and where when the library did not foresee it.

    A cost or a kind of target may be written by the user, and "'NoneType' object is not
    subscriptable" alone says nothing of the line to look at.

    Parameters
    ----------
    error : Exception
        Exception raised by a trial.

    Returns
    -------
    str
        Message of the error, with its type and place when the library did not raise it.
    """
    if isinstance(error, HmpError):
        return str(error)
    # the place crosses from another process as a note, the traceback does not
    place = getattr(error, "__notes__", None) or [where_from(error)]
    return f"{type(error).__name__}: {error} ({place[-1]})"
