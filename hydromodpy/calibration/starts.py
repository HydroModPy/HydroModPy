"""One search played from several starts, and what all its trials say of the values.

A method that walks down the cost ends in the valley where it starts. Played again from elsewhere,
it ends at the same place when the cost has one minimum. When it ends far away at a cost as low, the
measurements do not choose between the two, and no width computed around one of them can say it.

    spread(space, 5, seed)       five spaces, each with its start: the first one is the one asked
    together(space, results, seed)   the five searches as one, whose answer has the lowest cost
    endings(...)                 where each one ended
    good_ranges(result, 0.1)     the values of every trial that costs at most 10 % more than the best

`good_ranges` solves nothing: it reads the trials that were played anyway. It is the range the
search happened to visit, so it is at most the real one along a valley, and it is wide only because
trials there are really as good.
"""

from __future__ import annotations

import dataclasses
from collections.abc import Mapping, Sequence
from typing import Any

import numpy as np

from .method import Trial
from .parameters import Space
from .search import Result


def spread(space: Space, starts: int, seed: int) -> list[Space]:
    """The space of each search: the one asked, then others whose starts share out the bounds.

    The other starts are a Latin hypercube on the prior, so each parameter is taken from its low to
    its high values once.

    Parameters
    ----------
    space : Space
        Parameters of the search, whose own start is the first one.
    starts : int
        Number of searches. From `CalibrationOptions.starts` or `PhaseOptions.starts`.
    seed : int
        Seed of the draw, the same one gives the same starts.

    Returns
    -------
    list[Space]
        One space per search, the same bounds with another start.
    """
    from scipy.stats import qmc

    if starts == 1:
        return [space]
    drawn = space.from_unit(qmc.LatinHypercube(space.size, rng=seed).random(starts - 1))
    return [
        space,
        *(
            Space(
                {
                    name: dataclasses.replace(space.parameters[name], start=value)
                    for name, value in space.values(point).items()
                }
            )
            for point in drawn
        ),
    ]


def renumbered(trial: Trial, before: int) -> Trial:
    """A trial numbered after the `before` ones the searches in front of its own may play.

    Parameters
    ----------
    trial : Trial
        Trial of one search.
    before : int
        Largest number of trials of the searches before it.

    Returns
    -------
    Trial
        The trial with its number in the phase. A guess, numbered 0, stays one.
    """
    return dataclasses.replace(trial, number=trial.number + before) if trial.number else trial


def together(space: Space, results: Mapping[int, Result], seed: int) -> Result:
    """Several searches as one: every trial, and the answer of the one with the lowest cost.

    Parameters
    ----------
    space : Space
        Parameters of the search that was asked.
    results : Mapping[int, Result]
        Result of each search that gave one, by the trials that may stand before its own.
    seed : int
        Seed of the first search.

    Returns
    -------
    Result
        One result. It is settled when the search that found the answer is.
    """
    before, best = min(results.items(), key=lambda item: (item[1].best.cost, item[0]))
    if len(results) == 1 and before == 0:
        return best
    return dataclasses.replace(
        best,
        space=space,
        seed=seed,
        max_trials=sum(one.max_trials for one in results.values()),
        trials=[renumbered(t, n) for n in sorted(results) for t in results[n].trials],
        answer=dataclasses.replace(best.answer, trial=renumbered(best.best, before)),
    )


def endings(
    spaces: Sequence[Space], results: Mapping[int, Result], errors: Mapping[int, str], budget: int
) -> list[dict[str, Any]]:
    """Where each search started and ended, for the session and its report.

    Parameters
    ----------
    spaces : Sequence[Space]
        Space of each search, from `spread`.
    results : Mapping[int, Result]
        Result of each search that gave one, by the trials that may stand before its own.
    errors : Mapping[int, str]
        Why the other searches gave none, by the same number.
    budget : int
        Largest number of trials of one search.

    Returns
    -------
    list[dict[str, Any]]
        One row per search: `from`, `values` (SI), `cost`, `settled`, `trials` (first and last
        number) and `error`.
    """
    rows = []
    for k, space in enumerate(spaces):
        found = results.get(k * budget)
        rows.append(
            {
                "from": space.values(space.start()),
                "values": None if found is None else found.values,
                "cost": None if found is None else found.best.cost,
                "settled": found is not None and found.settled,
                "trials": None
                if found is None
                else [k * budget + found.trials[0].number, k * budget + found.trials[-1].number],
                "error": errors.get(k * budget),
            }
        )
    return rows


def good_ranges(result: Result, share: float) -> dict[str, Any] | None:
    """The values of the trials whose cost is at most `share` above the lowest one.

    Parameters
    ----------
    result : Result
        Result of the search, with the trials of every start.
    share : float
        Largest excess of cost, as a share of the best one. From `ReportNumbers.good_cost_share`.

    Returns
    -------
    dict[str, Any] | None
        `share`, `trials` (how many there are) and `ranges`, the lowest and the highest value of
        each parameter in SI. None when the best trial is alone.
    """
    played = [t for t in result.trials if not t.failed]
    lowest = min(t.cost for t in played)
    good = [t for t in played if t.cost <= lowest + share * abs(lowest)]
    if len({tuple(t.values.values()) for t in good}) < 2:
        return None
    return {
        "share": share,
        "trials": len(good),
        "ranges": {
            name: [min(t.values[name] for t in good), max(t.values[name] for t in good)]
            for name in result.space.names
        },
    }


def far_apart(space: Space, rows: Sequence[Mapping[str, Any]], share: float, apart: float) -> bool:
    """Whether two searches ended as good as each other at values that are not the same.

    Only the searches that ended by their own rule count: one that was cut short is on its way.

    Parameters
    ----------
    space : Space
        Parameters of the search.
    rows : Sequence[Mapping[str, Any]]
        Where each search ended, from `endings`.
    share : float
        Largest excess of cost of an answer as good as the best, as a share of it.
    apart : float
        Distance along one parameter from which two answers are two, as a share of its bounds.

    Returns
    -------
    bool
        True when the measurements do not choose between two answers.
    """
    ended = [row for row in rows if row["settled"]]
    if len(ended) < 2:
        return False
    lowest = min(row["cost"] for row in ended)
    good = [row for row in ended if row["cost"] <= lowest + share * abs(lowest)]
    points = np.array([space.point(row["values"]) for row in good])
    return bool(np.any(np.ptp(points, axis=0) > apart * space.width))
