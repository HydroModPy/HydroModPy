"""The simplex of Nelder and Mead (1965), with the coefficients of Gao and Han (2012).

A simplex of n + 1 points walks down the cost by replacing its worst point: it reflects it through
the middle of the others, goes further when the reflected point is the best one, comes back when it
is bad, and shrinks towards the best point when nothing helps. It needs no derivative and finds one
minimum, the one of the valley where it starts, with fewer trials than any other method here for two
or three parameters. The steps, the coefficients that depend on n and the two stopping tolerances are
the ones of `scipy.optimize.minimize(method="Nelder-Mead", adaptive=True)`, written here so that the
points a step may need next can be played in advance on the places left idle.

The points outside the bounds are brought back on them.
"""

from __future__ import annotations

import math

import numpy as np

from hydromodpy.options import Options, dev, expert

from ..method import Answer, Ask, BudgetSpent, Method, Proposals, best_of
from ..parameters import Space


class SimplexOptions(Options):
    """When the simplex stops: its sides and the spread of its costs are both under a tolerance."""

    tolerance: float | None = expert(
        None,
        gt=0,
        unit="-",
        description="Largest side of the simplex at which the search stops, relative on a log "
        "scale, else a share of the bounds. It also bounds the spread of the costs, relative.",
        unset="xatol and fatol",
        examples=[0.01],
    )
    xatol: float | None = expert(
        None,
        gt=0,
        description="Largest side of the simplex at which the search stops, on the scale of the "
        "search.",
        unset="auto_side, at most auto_side_share of the bounds",
        examples=[0.005],
    )
    fatol: float = expert(
        1e-4,
        ge=0,
        description="Largest difference of cost between the corners at which the search stops.",
    )
    first_step: float = expert(
        0.1,
        gt=0,
        le=1,
        unit="-",
        description="First side of the simplex along each parameter, as a share of its bounds. "
        "A larger one looks farther from the start.",
    )
    auto_side: float = dev(
        1e-4,
        gt=0,
        description="Largest side at which the search stops when xatol and tolerance are unset, "
        "on the scale of the search.",
    )
    auto_side_share: float = dev(
        1e-3,
        gt=0,
        unit="-",
        description="The same as a share of the bounds, for bounds narrower than auto_side, "
        "such as a storage in 1/m.",
    )


def _sides_allowed(space: Space, options: SimplexOptions) -> np.ndarray:
    """The largest side along each parameter where the search may stop.

    Parameters
    ----------
    space : Space
        Parameters of the search.
    options : SimplexOptions
        Options of the method.

    Returns
    -------
    np.ndarray
        Largest side along each parameter, (size,), on the scale of the search.
    """
    if options.tolerance is None and options.xatol is not None:
        return np.full(space.size, options.xatol)
    if options.tolerance is None:
        return np.minimum(options.auto_side, options.auto_side_share * space.width)
    return np.array(
        [
            math.log10(1 + options.tolerance) if p.scale == "log" else options.tolerance * width
            for p, width in zip(space.parameters.values(), space.width, strict=True)
        ]
    )


def nelder_mead(
    space: Space, options: SimplexOptions, rng: np.random.Generator, budget: int
) -> Proposals:
    """Walk a simplex down the cost from the start point.

    Parameters
    ----------
    space : Space
        Parameters of the search.
    options : SimplexOptions
        Options of the method.
    rng : np.random.Generator
        Random generator of the method interface, not used here.
    budget : int
        Number of trials the method may ask for.

    Yields
    ------
    Proposals
        Generator of points that returns an `Answer`.
    """
    n = space.size
    # Gao and Han (2012): the steps shorten when n grows, else the simplex flattens
    reflect, expand, contract, shrink = 1.0, 1 + 2 / n, 0.75 - 1 / (2 * n), 1 - 1 / n
    if n == 1:
        shrink = 0.5  # the formula gives 0, which would close the simplex at once
    start = space.start()
    corners = np.vstack([start, start + np.diag(options.first_step * space.width)])
    outside = corners > space.high
    corners = space.clip(np.where(outside, 2 * start - corners, corners))
    sides = _sides_allowed(space, options)
    seen = yield corners
    simplex, cost = corners, np.array([trial.cost for trial in seen])

    def at(coefficient: float) -> np.ndarray:
        """The point on the line from the worst corner through the middle of the others.

        Parameters
        ----------
        coefficient : float
            Distance from the middle, in units of the step from the worst corner to the middle.

        Returns
        -------
        np.ndarray
            Point on the scale of the search, brought back within the bounds.
        """
        return space.clip(middle + coefficient * (middle - simplex[-1]))

    try:
        while True:
            order = np.argsort(cost, kind="stable")
            simplex, cost = simplex[order], cost[order]
            flat = options.fatol if options.tolerance is None else options.tolerance * abs(cost[0])
            if np.all(np.abs(simplex[1:] - simplex[0]).max(axis=0) <= sides) and (
                np.abs(cost[1:] - cost[0]).max() <= flat
            ):
                return Answer(best_of(seen))
            middle = simplex[:-1].mean(axis=0)
            back, there = at(-contract), at(contract * reflect)
            further = at(reflect * expand)
            (reflected,) = yield Ask([at(reflect)], [back, further, there])
            seen.append(reflected)
            kept = reflected
            if reflected.cost < cost[0]:
                (kept,) = yield [further]
                seen.append(kept)
                if kept.cost >= reflected.cost:
                    kept = reflected
            elif reflected.cost >= cost[-2]:
                closer = there if reflected.cost < cost[-1] else back
                (kept,) = yield [closer]
                seen.append(kept)
                limit = min(reflected.cost, cost[-1])
                if kept.cost > limit or (closer is back and kept.cost == limit):
                    kept = None
            if kept is None:
                simplex[1:] = space.clip(simplex[0] + shrink * (simplex[1:] - simplex[0]))
                shrunk = yield simplex[1:]
                seen += shrunk
                cost[1:] = [trial.cost for trial in shrunk]
            else:
                simplex[-1], cost[-1] = kept.point, kept.cost
    except BudgetSpent:
        return Answer(best_of(seen), settled=False)


METHODS = {"scipy_nelder_mead": Method(nelder_mead, SimplexOptions)}
